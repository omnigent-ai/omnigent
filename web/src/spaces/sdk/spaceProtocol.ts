// Wire protocol between an uploaded space frame and the Omnigent web app.
// Framework-independent: no React or app imports, so the frame runtime, the
// host bridge and their tests share one definition of the envelope and its budgets.

export const SPACE_PROTOCOL_VERSION = 1;
export const SPACE_SDK_VERSION = 1;

/** Window messages exchanged before the per-mount MessagePort exists. */
export const SPACE_HELLO_MESSAGE_TYPE = "omnigentSpace:hello";
export const SPACE_CONNECT_MESSAGE_TYPE = "omnigentSpace:connect";
/** Sent by the frame as its document is about to leave the page; the host stops the frame. */
export const SPACE_LEAVING_MESSAGE_TYPE = "omnigentSpace:leaving";
/** Sent by the frame to report an error in its own document; carries enumerated values only. */
export const SPACE_REPORT_MESSAGE_TYPE = "omnigentSpace:report";

/**
 * Budgets enforced by both sides. The server is the authorization boundary; these only
 * keep a misbehaving frame from flooding the host or the RPC route.
 */
export const SPACE_LIMITS = {
  /** Serialized size of one port message, request or response (matches the RPC route's 64 KiB budget). */
  maxMessageBytes: 64 * 1024,
  /** Requests a frame may have outstanding at once. */
  maxInFlightRequests: 8,
  /** Requests a frame may start per rolling minute. */
  maxRequestsPerMinute: 240,
  /** Malformed or out-of-budget messages tolerated before the host closes the port. */
  maxProtocolViolations: 20,
  defaultDeadlineMs: 15_000,
  maxDeadlineMs: 60_000,
  minDeadlineMs: 100,
  /** Ready handshake budget for `connect()`. */
  connectTimeoutMs: 10_000,
  minWatchIntervalMs: 1_000,
  maxWatchIntervalMs: 5 * 60_000,
  maxWatchBackoffMs: 30_000,
  /** Consecutive failed polls after which a watch reports `stale` instead of `reconnecting`. */
  watchStaleAfterFailures: 3,
  maxListLimit: 100,
  /** Tickets per page; a ticket row is long enough that the 64 KiB message cap bounds this. */
  maxTicketListLimit: 50,
  defaultTicketListLimit: 20,
  maxIdentifierLength: 64,
  /** Characters an app may put in a New session prompt; the prompt travels in the page URL. */
  maxSessionPromptLength: 6000,
  /** Maximum character length of an external URL passed to `navigation.v1.openUrl`. */
  maxExternalUrlLength: 4096,
  maxOperationIdLength: 128,
  maxJsonDepth: 16,
  maxJsonNodes: 16_384,
} as const;

export type SpaceCapability = "data.read" | "data.write" | "sessions.read" | "tickets.read";

export const SPACE_DATA_METHODS = [
  "data.v1.get",
  "data.v1.list",
  "data.v1.changes",
  "data.v1.create",
  "data.v1.replace",
  "data.v1.delete",
] as const;
/**
 * `sessions.v1.pendingInput` says which of the viewer's sessions wait for their answer (a question
 * or a permission approval), and with `subscribe` keeps telling the frame as that changes.
 * `sessions.v1.showPendingInput` asks Omnigent to show a session's own answer UI beside an element,
 * after a click in the space. Omnigent draws that UI and takes the answer itself: space code never
 * sees the question, its options or the answer, and has no way to answer.
 */
export const SPACE_SESSION_METHODS = [
  "sessions.v1.list",
  "sessions.v1.pendingInput",
  "sessions.v1.showPendingInput",
] as const;
/**
 * `tickets.v1.summary` and `tickets.v1.list` read a Factory project's tickets as the viewer. They
 * need `tickets.read`. A call names its project with `projectId`; without one, the project whose
 * Home tab shows the space is read, and the host refuses the call with `UNSUPPORTED` when there is
 * neither. Results carry only overview fields.
 */
export const SPACE_TICKET_METHODS = ["tickets.v1.summary", "tickets.v1.list"] as const;
/** The characters and length a space may use to name a Factory project. */
// `.` and `..` would be path segments in the project route, so they are never IDs.
export const SPACE_PROJECT_ID_PATTERN = /^(?!\.\.?$)[A-Za-z0-9_.:-]{1,128}$/;
/**
 * Open an Omnigent page. They need no capability: the page is one the viewer could open by
 * URL, nothing starts until the viewer acts on it, and the host opens it only right after a
 * click inside the app.
 */
export const SPACE_NAVIGATION_METHODS = [
  "navigation.v1.newSession",
  "navigation.v1.openSession",
  "navigation.v1.newAutomation",
  "navigation.v1.openUrl",
] as const;

/**
 * Where a navigation call opens its page:
 * - `tab`: a new browser tab (the default).
 * - `panel`: a pane beside the space, which keeps running. New session starts there and the
 *   pane then shows the session. Sessions only; automations open in a tab or the page.
 * - `page`: this tab, in place of the space. The browser's Back button returns to it.
 */
export const SPACE_NAVIGATION_DISPLAYS = ["tab", "panel", "page"] as const;
export type SpaceNavigationDisplay = (typeof SPACE_NAVIGATION_DISPLAYS)[number];

/**
 * `agent.v1.request` asks the viewer's space session to carry out one of the space's declared
 * actions. It needs no capability but, like navigation, a click inside the app, and the viewer
 * must be able to edit the space. `agent.v1.progress` reads how far actions have got.
 */
export const SPACE_AGENT_METHODS = ["agent.v1.request", "agent.v1.progress"] as const;

/**
 * `ui.v1.selection` reports what the viewer selected in the space (or `null` once cleared), so
 * Omnigent can offer Reply and Ask in side chat for it, as in a session. The SDK sends it by
 * itself; spaces do not call it.
 */
export const SPACE_UI_METHODS = ["ui.v1.selection"] as const;

export type SpaceDataMethod = (typeof SPACE_DATA_METHODS)[number];
export type SpaceSessionMethod = (typeof SPACE_SESSION_METHODS)[number];
export type SpaceTicketMethod = (typeof SPACE_TICKET_METHODS)[number];
export type SpaceNavigationMethod = (typeof SPACE_NAVIGATION_METHODS)[number];
export type SpaceAgentMethod = (typeof SPACE_AGENT_METHODS)[number];
export type SpaceUiMethod = (typeof SPACE_UI_METHODS)[number];
export type SpaceMethod =
  | SpaceDataMethod
  | SpaceSessionMethod
  | SpaceTicketMethod
  | SpaceNavigationMethod
  | SpaceAgentMethod
  | SpaceUiMethod;

/** The capability a published revision must hold for each method; `null` when none is needed. */
export const SPACE_METHOD_CAPABILITY: Record<SpaceMethod, SpaceCapability | null> = {
  "data.v1.get": "data.read",
  "data.v1.list": "data.read",
  "data.v1.changes": "data.read",
  "data.v1.create": "data.write",
  "data.v1.replace": "data.write",
  "data.v1.delete": "data.write",
  "sessions.v1.list": "sessions.read",
  "sessions.v1.pendingInput": "sessions.read",
  "sessions.v1.showPendingInput": "sessions.read",
  "tickets.v1.summary": "tickets.read",
  "tickets.v1.list": "tickets.read",
  "navigation.v1.newSession": null,
  "navigation.v1.openSession": null,
  "navigation.v1.newAutomation": null,
  "navigation.v1.openUrl": null,
  "agent.v1.request": null,
  "agent.v1.progress": null,
  "ui.v1.selection": null,
};

/** Methods with side effects. They are never retried automatically. */
export const SPACE_MUTATING_METHODS: ReadonlySet<SpaceMethod> = new Set<SpaceMethod>([
  "data.v1.create",
  "data.v1.replace",
  "data.v1.delete",
  "navigation.v1.newSession",
  "navigation.v1.openSession",
  "navigation.v1.newAutomation",
  "navigation.v1.openUrl",
  "agent.v1.request",
]);

export type SpaceErrorCode =
  | "INVALID_ARGUMENT"
  | "NOT_FOUND"
  | "CONFLICT"
  | "PERMISSION_DENIED"
  | "UNAUTHENTICATED"
  /** The method or capability is not implemented or not advertised for this revision. */
  | "UNSUPPORTED"
  /** Transient transport or server failure; a read may be retried. */
  | "UNAVAILABLE"
  | "DEADLINE_EXCEEDED"
  | "CANCELLED"
  | "RESOURCE_EXHAUSTED"
  /** The published revision changed; reload to run the new one. */
  | "REVISION_CHANGED"
  /** Stored state failed validation on the server. Not a version conflict; retrying will not help. */
  | "DATA_LOSS"
  /** The write would break one of the space's rules; the message says which. Retrying will not help. */
  | "CONSTRAINT_VIOLATION"
  | "DISPOSED"
  | "INTERNAL";

export const SPACE_ERROR_CODES: ReadonlySet<string> = new Set<SpaceErrorCode>([
  "INVALID_ARGUMENT",
  "NOT_FOUND",
  "CONFLICT",
  "PERMISSION_DENIED",
  "UNAUTHENTICATED",
  "UNSUPPORTED",
  "UNAVAILABLE",
  "DEADLINE_EXCEEDED",
  "CANCELLED",
  "RESOURCE_EXHAUSTED",
  "REVISION_CHANGED",
  "DATA_LOSS",
  "CONSTRAINT_VIOLATION",
  "DISPOSED",
  "INTERNAL",
]);

/**
 * In-frame errors a frame or its host reports to the server. Each category lists the details it
 * may carry; a category with none takes no detail. The server accepts exactly these values, so
 * a report never carries content. Keep `server` in `omnigent/spaces/frame_errors.py` in step.
 */
export const SPACE_FRAME_ERROR_DETAILS = {
  /** An uncaught error or rejected promise in the frame's script, by its error name. */
  script_error: ["Error", "TypeError", "ReferenceError", "SyntaxError", "RangeError", "other"],
  /** A Content Security Policy violation in the frame, by the directive it broke. */
  policy_blocked: [
    "default-src",
    "script-src",
    "style-src",
    "img-src",
    "font-src",
    "media-src",
    "connect-src",
    "frame-src",
    "child-src",
    "worker-src",
    "object-src",
    "form-action",
    "manifest-src",
    "base-uri",
    "other",
  ],
  /** A data call the server refused or failed, by its error code. */
  rpc_failed: [...SPACE_ERROR_CODES, "other"],
  /** The frame's revision was replaced while it ran. */
  revision_changed: ["REVISION_CHANGED"],
  /** The frame never said hello, so its SDK never connected. */
  connect_timeout: [],
  /** The viewer declined to let the space read their sessions. */
  consent_declined: ["sessions_read", "tickets_read"],
  /** The host closed the frame's port after too many invalid messages. */
  protocol_violations: ["protocol_violations"],
} as const satisfies Record<string, readonly string[]>;

export type SpaceFrameErrorCategory = keyof typeof SPACE_FRAME_ERROR_DETAILS;

/**
 * Codes as they travel to the frame. A well-formed code the web app does not know yet is
 * passed through unchanged so newer servers can add codes without being misreported.
 */
export type SpaceWireErrorCode = SpaceErrorCode | (string & Record<never, never>);

const WIRE_ERROR_CODE_PATTERN = /^[A-Z][A-Z0-9_]{1,63}$/;

export function isWellFormedErrorCode(value: unknown): value is string {
  return typeof value === "string" && WIRE_ERROR_CODE_PATTERN.test(value);
}

export interface SpaceWireError {
  code: SpaceWireErrorCode;
  message: string;
  /** The server's request ID, for support; not part of the message a space shows. */
  requestId?: string;
  /** Set on a failed change whose response was lost or failed on the server: it may have been applied. */
  mayHaveApplied?: boolean;
}

/** Context the host sends once per port. Contains no credentials, URLs, or routing parameters. */
export interface SpaceInitContext {
  protocol: typeof SPACE_PROTOCOL_VERSION;
  app: { id: string; name: string };
  revisionId: string;
  /**
   * The signed-in viewer (not the app owner): an opaque ID stable within this space (records
   * name their authors the same way), and a real name to show or `null`; never a login or email.
   */
  viewer: { id: string; displayName: string | null };
  /** Capabilities granted to this viewer for this revision. */
  capabilities: SpaceCapability[];
  /**
   * `writeData` changes shared records; `writeOwnData` changes the viewer's own records of
   * per-viewer collections, which Can view is enough for. Older hosts omit `writeOwnData`.
   */
  permissions: { writeData: boolean; writeOwnData?: boolean; publish: boolean };
  colorScheme: "light" | "dark";
  /** A template preview: data lives in memory and actions are off. Older hosts omit it. */
  preview?: boolean;
  /** Off screen when the frame connects; a later change follows as a `ui.visibility` event. Older hosts omit it. */
  hidden?: boolean;
  /** Watch reads an earlier frame of this app made in the same context; see `spaceWatchCache`. */
  cachedReads?: SpaceCachedRead[];
  /** The app's look when the frame connects; a change follows as a `ui.theme` event. Older hosts omit it. */
  theme?: SpaceTheme;
  /**
   * True when ticket calls can be answered here: the space is a Factory project's Home and holds
   * `tickets.read`. The project itself is never named to the frame.
   */
  ticketsAvailable?: boolean;
  /**
   * True when the space holds `tickets.read` and the host can read a project the space names
   * itself. The viewer still decides per project; no project is named to the frame.
   */
  ticketProjectsAvailable?: boolean;
}

/** The app's look as a frame applies it: its scheme and the values of the design tokens (`--omni-*`). */
export interface SpaceTheme {
  colorScheme: "light" | "dark";
  tokens: Record<string, string>;
}

/** A `data.v1.list` first page, in the SDK's shape, that a watch read before. */
export interface SpaceCachedRead {
  method: "data.v1.list";
  params: { collection: string; limit?: number };
  result: { items: unknown[]; nextCursor: string | null };
  /** When the host read it (ISO 8601). */
  readAt: string;
  /** When the frame must stop using it (ISO 8601). */
  expiresAt: string;
}

export interface SpaceInitMessage {
  v: typeof SPACE_PROTOCOL_VERSION;
  kind: "init";
  context: SpaceInitContext;
}

export interface SpaceRequestMessage {
  v: typeof SPACE_PROTOCOL_VERSION;
  kind: "request";
  id: string;
  method: SpaceMethod;
  params: Record<string, unknown>;
  deadlineMs: number;
  /** Set by a watch's poll: the host may keep this read's result for a later frame. */
  watch?: true;
}

export interface SpaceCancelMessage {
  v: typeof SPACE_PROTOCOL_VERSION;
  kind: "cancel";
  id: string;
}

export type SpaceResponseMessage =
  | { v: typeof SPACE_PROTOCOL_VERSION; kind: "response"; id: string; ok: true; result: unknown }
  | {
      v: typeof SPACE_PROTOCOL_VERSION;
      kind: "response";
      id: string;
      ok: false;
      error: SpaceWireError;
    };

/**
 * Tells the frame whether the viewer's space session is being created: from their Create session
 * until that session has the requests made before it. Requests wait for it meanwhile.
 */
export interface SpaceAgentStartingMessage {
  v: typeof SPACE_PROTOCOL_VERSION;
  kind: "event";
  event: "agent.starting";
  starting: boolean;
}

/** What a session waits for the viewer to answer. */
export type SpacePendingInputKind = "question" | "permission" | "other";

/** One of the viewer's sessions waiting for their answer, as a space sees it: never the content. */
export interface SpacePendingInputItem {
  sessionId: string;
  /** The oldest waiting prompt's kind. */
  kind: SpacePendingInputKind;
  /** How many prompts wait. */
  count: number;
  /** When the session last changed, on the clock `sessions.v1.list` reports `updatedAt` in. */
  since: number;
}

/**
 * The sessions waiting for the viewer's answer changed, after `sessions.v1.pendingInput` subscribed.
 * `answered` names the sessions among the previous report's that the viewer answered (the host's
 * sidebar still lists them with nothing waiting). A session that left for any other reason, such
 * as scrolling out of the loaded window, is not named.
 */
export interface SpacePendingInputEventMessage {
  v: typeof SPACE_PROTOCOL_VERSION;
  kind: "event";
  event: "sessions.pendingInput";
  items: SpacePendingInputItem[];
  answered: string[];
}

/**
 * The answer UI that `sessions.v1.showPendingInput` opened (named by its `token`) closed;
 * `answered` says whether the session no longer waits for the viewer.
 */
export interface SpacePendingInputClosedMessage {
  v: typeof SPACE_PROTOCOL_VERSION;
  kind: "event";
  event: "sessions.pendingInputClosed";
  token: string;
  answered: boolean;
}

/**
 * Sent after `sessions.pendingInputClosed` once the space has had a chance to redraw and the host
 * confirmed focus remained in the space frame: asks the SDK to restore focus to the opener.
 */
export interface SpacePendingInputFocusMessage {
  v: typeof SPACE_PROTOCOL_VERSION;
  kind: "event";
  event: "sessions.pendingInputFocus";
  token: string;
}

export type SpaceFrameMessage = SpaceRequestMessage | SpaceCancelMessage;
export interface SpaceThemeMessage {
  v: typeof SPACE_PROTOCOL_VERSION;
  kind: "event";
  event: "ui.theme";
  theme: SpaceTheme;
}

/**
 * The viewer's decision on letting the space see their sessions is open (`pending`) or made. While
 * it is open, the deadlines of the frame's `sessions.v1.*` calls do not run: they wait for the viewer.
 */
export interface SpaceSessionsConsentMessage {
  v: typeof SPACE_PROTOCOL_VERSION;
  kind: "event";
  event: "sessions.consent";
  pending: boolean;
}

/**
 * Whether Omnigent keeps the frame off screen (`hidden`), to show it again later without loading
 * it anew. While it does, the frame's polls wait; they run once it shows again.
 */
export interface SpaceVisibilityMessage {
  v: typeof SPACE_PROTOCOL_VERSION;
  kind: "event";
  event: "ui.visibility";
  hidden: boolean;
}

export type SpaceHostMessage =
  | SpaceInitMessage
  | SpaceResponseMessage
  | SpaceAgentStartingMessage
  | SpaceVisibilityMessage
  | SpacePendingInputEventMessage
  | SpacePendingInputClosedMessage
  | SpacePendingInputFocusMessage
  | SpaceSessionsConsentMessage
  | SpaceThemeMessage;

const REQUEST_ID_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;

function isPlainObject(value: unknown): value is Record<string, unknown> {
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    return false;
  }
  const prototype = Object.getPrototypeOf(value);
  return prototype === Object.prototype || prototype === null;
}

/** One of the viewer's own sessions, as a space with `sessions.read` sees it. */
export interface SpaceViewerSession {
  id: string;
  title: string;
  status: string;
  harness: string | null;
  agentName: string | null;
  createdAt: number | null;
  updatedAt: number | null;
  unread: boolean;
  needsInput: boolean;
  backgroundWork: boolean;
}

export interface SpaceSessionListRequest {
  limit: number;
  after?: string;
}

/** A Factory ticket as a space with `tickets.read` sees it: the overview's fields only. */
export interface SpaceTicket {
  id: string;
  /** The ticket's display number, or null when the project has none. */
  number: number | null;
  title: string;
  stageId: string;
  /** Whether the ticket waits for an answer or sign-off from a person. */
  needsInput: boolean;
  /** When the ticket last changed, in Unix seconds. */
  updatedAt: number;
  /**
   * The role the ticket is assigned to. A retired role still counts as assigned; free-text
   * assignees are never shared, since they can be a person's email.
   */
  assignee: SpaceTicketAssignee | null;
  /** Whether the viewer owns the ticket. False when the viewer or the owner is unknown. */
  ownedByViewer: boolean;
  /**
   * A key that groups tickets by owner without naming the owner. It is stable only while this page
   * load lasts, so do not store it in records; null when the ticket has no owner.
   */
  ownerKey: string | null;
}

/** A Factory role, the agent identity a ticket is assigned to. */
export interface SpaceTicketAssignee {
  id: string;
  name: string;
}

/** One stage of the bound project's board, with how many tickets it holds. */
export interface SpaceTicketStage {
  id: string;
  name: string;
  /** How an end stage finishes its tickets; null on an active stage. */
  outcome: "done" | "cancelled" | null;
  /** Tickets in the stage, exact up to a cap; null when the server could not count them. */
  count: number | null;
  /** True when `count` stopped at the cap, so the stage holds more tickets. */
  more: boolean;
}

export interface SpaceTicketSummary {
  stages: SpaceTicketStage[];
}

export interface SpaceTicketPage {
  items: SpaceTicket[];
  nextCursor: string | null;
}

export function isSpaceNavigationMethod(value: unknown): value is SpaceNavigationMethod {
  return (
    typeof value === "string" && (SPACE_NAVIGATION_METHODS as readonly string[]).includes(value)
  );
}

export function isSpaceTicketMethod(value: unknown): value is SpaceTicketMethod {
  return typeof value === "string" && (SPACE_TICKET_METHODS as readonly string[]).includes(value);
}

export function isSpaceMethod(value: unknown): value is SpaceMethod {
  return typeof value === "string" && Object.hasOwn(SPACE_METHOD_CAPABILITY, value);
}

/** Reject values JSON.stringify would silently change, including non-finite numbers and Dates. */
export function isJsonDocumentValue(value: unknown): boolean {
  let remaining = SPACE_LIMITS.maxJsonNodes;
  function visit(entry: unknown, depth: number): boolean {
    remaining -= 1;
    if (remaining < 0 || depth > SPACE_LIMITS.maxJsonDepth) return false;
    if (entry === null || typeof entry === "string" || typeof entry === "boolean") return true;
    if (typeof entry === "number") {
      return Number.isFinite(entry) && (!Number.isInteger(entry) || Number.isSafeInteger(entry));
    }
    if (Array.isArray(entry)) {
      for (const item of entry) {
        if (!visit(item, depth + 1)) return false;
      }
      return true;
    }
    if (!isPlainObject(entry)) return false;
    for (const item of Object.values(entry)) {
      if (!visit(item, depth + 1)) return false;
    }
    return true;
  }
  try {
    return visit(value, 0);
  } catch {
    return false;
  }
}

/** UTF-8 size of the JSON encoding, or undefined when the value is not JSON-serializable. */
export function serializedByteLength(value: unknown): number | undefined {
  let json: string | undefined;
  try {
    json = JSON.stringify(value);
  } catch {
    return undefined;
  }
  if (json === undefined) {
    return undefined;
  }
  return new TextEncoder().encode(json).length;
}

/** Levels a request envelope may add around a document of `maxJsonDepth`. */
const ENVELOPE_DEPTH = 8;

/**
 * Whether `value` is plain JSON whose encoding could fit in `maxBytes`, checked without
 * serializing it. Every value counts each time it is reached, so a shared reference costs as
 * much as its copies would, and each node, string and key adds to a lower bound on the encoded
 * size: a small message whose repeated references would expand when serialized stops here
 * after at most about `maxBytes` steps, before `JSON.stringify` builds anything.
 */
function fitsMessageBudget(value: unknown, maxBytes: number): boolean {
  let bytes = 0;
  function visit(entry: unknown, depth: number): boolean {
    bytes += 1;
    if (bytes > maxBytes || depth > SPACE_LIMITS.maxJsonDepth + ENVELOPE_DEPTH) return false;
    if (entry === null || typeof entry === "number" || typeof entry === "boolean") return true;
    if (typeof entry === "string") {
      // A UTF-8 encoding is never shorter than the string's UTF-16 length.
      bytes += entry.length;
      return bytes <= maxBytes;
    }
    if (Array.isArray(entry)) {
      for (let index = 0; index < entry.length; index += 1) {
        if (!visit(entry[index], depth + 1)) return false;
      }
      return true;
    }
    if (!isPlainObject(entry)) return false;
    for (const key in entry) {
      if (!Object.hasOwn(entry, key)) continue;
      bytes += key.length + 1;
      if (!visit(entry[key], depth + 1)) return false;
    }
    return true;
  }
  return visit(value, 0);
}

export type FrameMessageParseResult =
  { ok: true; message: SpaceFrameMessage } | { ok: false; reason: string; requestId?: string };

/** Strictly validates a message received on the host side of the port. */
export function parseFrameMessage(data: unknown): FrameMessageParseResult {
  if (!isPlainObject(data)) {
    return { ok: false, reason: "message is not an object" };
  }
  const requestId =
    typeof data.id === "string" && REQUEST_ID_PATTERN.test(data.id) ? data.id : undefined;
  if (data.v !== SPACE_PROTOCOL_VERSION) {
    return { ok: false, reason: "unsupported protocol version", requestId };
  }
  // A message from the frame is untrusted: bound the work before serializing it.
  const size = fitsMessageBudget(data, SPACE_LIMITS.maxMessageBytes)
    ? serializedByteLength(data)
    : undefined;
  if (size === undefined || size > SPACE_LIMITS.maxMessageBytes) {
    return { ok: false, reason: "message exceeds the size budget", requestId };
  }
  if (requestId === undefined) {
    return { ok: false, reason: "missing or invalid request id" };
  }
  if (data.kind === "cancel") {
    const allowed = ["v", "kind", "id"];
    if (Object.keys(data).some((key) => !allowed.includes(key))) {
      return { ok: false, reason: "unexpected cancel fields", requestId };
    }
    return { ok: true, message: { v: SPACE_PROTOCOL_VERSION, kind: "cancel", id: requestId } };
  }
  if (data.kind !== "request") {
    return { ok: false, reason: "unknown message kind", requestId };
  }
  const allowed = ["v", "kind", "id", "method", "params", "deadlineMs", "watch"];
  if (Object.keys(data).some((key) => !allowed.includes(key))) {
    return { ok: false, reason: "unexpected request fields", requestId };
  }
  if (!isSpaceMethod(data.method)) {
    return { ok: false, reason: "unknown method", requestId };
  }
  if (!isPlainObject(data.params)) {
    return { ok: false, reason: "params must be an object", requestId };
  }
  if (data.watch !== undefined && data.watch !== true) {
    return { ok: false, reason: "watch must be true when present", requestId };
  }
  if (
    (data.method === "data.v1.create" || data.method === "data.v1.replace") &&
    !isJsonDocumentValue(data.params.value)
  ) {
    return { ok: false, reason: "document value is not supported JSON", requestId };
  }
  const deadlineMs =
    typeof data.deadlineMs === "number" && Number.isFinite(data.deadlineMs)
      ? Math.min(Math.max(data.deadlineMs, SPACE_LIMITS.minDeadlineMs), SPACE_LIMITS.maxDeadlineMs)
      : SPACE_LIMITS.defaultDeadlineMs;
  return {
    ok: true,
    message: {
      v: SPACE_PROTOCOL_VERSION,
      kind: "request",
      id: requestId,
      method: data.method,
      params: data.params,
      deadlineMs,
      ...(data.watch === true ? { watch: true as const } : {}),
    },
  };
}

export function isSpaceErrorCode(value: unknown): value is SpaceErrorCode {
  return typeof value === "string" && SPACE_ERROR_CODES.has(value);
}
