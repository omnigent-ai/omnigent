/** Wire protocol of the Chrome browser stream; the runner's `chrome_browser.py` is its other end. */

/** The host has no Chrome browser configured; retrying cannot help. */
const WS_CLOSE_NOT_CONFIGURED = 4404;
/** Only the session's owner may see its Chrome browser. */
const WS_CLOSE_OWNER_ONLY = 4403;
/** The session's runner isn't connected to the server. */
const WS_CLOSE_RUNNER_OFFLINE = 4503;
/** The server refused the viewer. */
const WS_CLOSE_POLICY_VIOLATION = 1008;
/** A keyed dial reached the wrong replica; the terminal's `WS_CLOSE_WRONG_REPLICA`. */
export const WS_CLOSE_WRONG_REPLICA = 4400;
/** A normal close; before `ready` it means the runner has no Chrome browser route. */
const WS_CLOSE_NORMAL = 1000;
/** The host is signing its Chrome profile in; attach again once setup ends. */
export const WS_CLOSE_SETTING_UP = 4409;

export interface ChromeBrowserFrame {
  seq: number;
  /** Page size in CSS pixels, which pointer coordinates use. */
  width: number;
  height: number;
  jpeg: Uint8Array<ArrayBuffer>;
}

export interface ChromeBrowserTab {
  id: string;
  title: string;
  url: string;
}

/** How this connection's new-tab requests ended, by request id. */
export interface TabRequestAnswers {
  /** Request id -> the tab it opened. */
  opened: Record<string, string>;
  /** Requests no tab opened for. */
  failed: string[];
}

export interface ChromeBrowserState {
  url: string;
  title: string;
  canGoBack: boolean;
  canGoForward: boolean;
  loading: boolean;
  tabId: string | null;
  tabs: ChromeBrowserTab[];
  /** From a host that answers requests by id; an older one leaves it out. */
  requests?: TabRequestAnswers;
  /** Whether a page opened the shown tab, as a pop-up; an older host leaves it out. */
  openedByPage?: boolean;
}

/** Whether the host's Chrome profile can open the shown page; see the runner's `chrome_browser_profile.py`. */
export type ChromeBrowserProfileStatus = "ready" | "needs_setup" | "setting_up" | "setup_failed";

const PROFILE_STATUSES: readonly ChromeBrowserProfileStatus[] = [
  "ready",
  "needs_setup",
  "setting_up",
  "setup_failed",
];

export interface ChromeBrowserProfile {
  status: ChromeBrowserProfileStatus;
  /** A fixed reason from the host, e.g. why setup failed. */
  message?: string;
  /** The session that started a running setup. */
  startedBySession?: string;
  /** The running setup finishes when its window closes, so the card says to close it. */
  closeWhenDone?: boolean;
}

/** A `select_tab`, `new_tab` or `close_tab` the runner couldn't carry out. */
export interface FailedTabAction {
  action: "select_tab" | "new_tab" | "close_tab";
  tabId?: string;
}

const TAB_ACTIONS: readonly FailedTabAction["action"][] = ["select_tab", "new_tab", "close_tab"];

function failedTabAction(message: Record<string, unknown>): FailedTabAction | undefined {
  const action = TAB_ACTIONS.find((known) => known === message.failed_tab_action);
  if (!action) return undefined;
  return typeof message.tab_id === "string" ? { action, tabId: message.tab_id } : { action };
}

/** A design tools' page operation the runner answers (its `chrome_browser_design.py`). */
export type ChromeBrowserDesignOp = "hit_test" | "react";

const DESIGN_OPS: readonly ChromeBrowserDesignOp[] = ["hit_test", "react"];

/**
 * A design tools' page operation: the element at a point in the page's CSS pixels, or the
 * components round the element a hit test keyed.
 */
export type ChromeBrowserDesignRequest =
  { op: "hit_test"; x: number; y: number } | { op: "react"; key: string };

export type ChromeBrowserServerMessage =
  /**
   * `tabControls`: the runner opens and closes tabs; an older one only selects them.
   * `tabRequests`: it also answers each new tab's `request_id`, in every `state`.
   * `designOps`: the design tools' page operations it answers; none from an older one.
   */
  | {
      type: "ready";
      readOnly: boolean;
      tabControls: boolean;
      tabRequests: boolean;
      designOps: ChromeBrowserDesignOp[];
    }
  | { type: "state"; state: ChromeBrowserState }
  /** `failed`: the tab action the notice says the runner couldn't carry out. */
  | { type: "notice"; message: string; failed?: FailedTabAction }
  | { type: "profile"; profile: ChromeBrowserProfile }
  /** A `design` request's answer: the page's JSON, as a string (untrusted), or why there's none. */
  | { type: "design_result"; id: string; result?: string; error?: string }
  /** The page asked to open Okta Verify, which a headless Chrome can't; its own scheme only. */
  | { type: "okta_verify"; url: string }
  /** The page refuses this Chrome profile (`reason`), or stopped refusing (null). */
  | { type: "sign_in_wall"; reason: SignInWallReason | null };

/** Why a page's sign-in can't finish in this Chrome profile; the pane offers the sign-in window. */
export type SignInWallReason = "managed_profile";
const SIGN_IN_WALL_REASONS: readonly SignInWallReason[] = ["managed_profile"];
/** Okta Verify's own app-link scheme, the one the viewers hand to the desktop. */
export const OKTA_VERIFY_SCHEME = "com-okta-authenticator:";

export type ChromeBrowserClientMessage =
  | { type: "frame_ack"; seq: number }
  /** Size in CSS pixels; runners that predate `device_scale_factor` ignore it. */
  | { type: "resize"; width: number; height: number; device_scale_factor: number }
  | {
      type: "mouse";
      event: "move" | "down" | "up" | "wheel";
      x: number;
      y: number;
      button: MouseButtonName;
      buttons: number;
      modifiers: number;
      click_count?: number;
      delta_x?: number;
      delta_y?: number;
    }
  | {
      type: "key";
      event: "down" | "up";
      key: string;
      code: string;
      key_code: number;
      modifiers: number;
      text?: string;
    }
  | { type: "text"; text: string }
  | { type: "navigate"; url: string }
  | { type: "back" | "forward" | "reload" }
  | { type: "select_tab"; id: string }
  /** Open a tab, blank without `url`, and show it; one `request_id` opens one tab. */
  | { type: "new_tab"; url?: string; request_id?: string }
  | { type: "close_tab"; id: string }
  /** A design tools' page operation. */
  | ({ type: "design"; id: string } & ChromeBrowserDesignRequest);

export type MouseButtonName = "none" | "left" | "middle" | "right";

export function chromeBrowserAttachPath(
  sessionId: string,
  readOnly: boolean,
  hostId?: string,
): string {
  const params = new URLSearchParams();
  if (readOnly) params.set("read_only", "true");
  // A WebSocket handshake cannot carry headers, so the routing key rides the query.
  if (hostId) params.set("omnigent_slice_key", hostId);
  const query = params.toString();
  const path = `/v1/sessions/${encodeURIComponent(sessionId)}/resources/chrome_browser/attach`;
  return query ? `${path}?${query}` : path;
}

/** Split a binary message into its JSON header and JPEG; null when malformed. */
export function decodeFrame(buffer: ArrayBuffer): ChromeBrowserFrame | null {
  if (buffer.byteLength < 4) return null;
  const headerLength = new DataView(buffer).getUint32(0);
  if (headerLength === 0 || 4 + headerLength > buffer.byteLength) return null;
  try {
    const header: unknown = JSON.parse(
      new TextDecoder().decode(new Uint8Array(buffer, 4, headerLength)),
    );
    if (typeof header !== "object" || header === null) return null;
    const { seq, width, height } = header as Record<string, unknown>;
    if (typeof seq !== "number" || typeof width !== "number" || typeof height !== "number") {
      return null;
    }
    return { seq, width, height, jpeg: new Uint8Array(buffer, 4 + headerLength) };
  } catch {
    return null;
  }
}

function tabsFrom(value: unknown): ChromeBrowserTab[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((tab) =>
    typeof tab === "object" && tab !== null && typeof tab.id === "string"
      ? [{ id: tab.id, title: String(tab.title ?? ""), url: String(tab.url ?? "") }]
      : [],
  );
}

function requestAnswersFrom(message: Record<string, unknown>): TabRequestAnswers | undefined {
  const { opened_requests: opened, failed_requests: failed } = message;
  if (typeof opened !== "object" || opened === null || Array.isArray(opened)) return undefined;
  return {
    opened: Object.fromEntries(
      Object.entries(opened).filter(
        (entry): entry is [string, string] => typeof entry[1] === "string",
      ),
    ),
    failed: Array.isArray(failed) ? failed.filter((id) => typeof id === "string") : [],
  };
}

/** Parse a text message from the runner; null for anything this build does not know. */
export function parseServerMessage(text: string): ChromeBrowserServerMessage | null {
  let payload: unknown;
  try {
    payload = JSON.parse(text);
  } catch {
    return null;
  }
  if (typeof payload !== "object" || payload === null) return null;
  const message = payload as Record<string, unknown>;
  if (message.type === "ready") {
    return {
      type: "ready",
      readOnly: message.read_only === true,
      tabControls: message.tab_controls === true,
      tabRequests: message.tab_requests === true,
      designOps: Array.isArray(message.design_ops)
        ? DESIGN_OPS.filter((op) => (message.design_ops as unknown[]).includes(op))
        : [],
    };
  }
  if (message.type === "design_result" && typeof message.id === "string") {
    if (typeof message.result === "string") {
      return { type: "design_result", id: message.id, result: message.result };
    }
    return {
      type: "design_result",
      id: message.id,
      error: typeof message.error === "string" ? message.error : "The browser didn't answer.",
    };
  }
  if (
    message.type === "okta_verify" &&
    typeof message.url === "string" &&
    message.url.startsWith(OKTA_VERIFY_SCHEME)
  ) {
    return { type: "okta_verify", url: message.url };
  }
  if (message.type === "sign_in_wall") {
    const reason = SIGN_IN_WALL_REASONS.find((known) => known === message.reason) ?? null;
    return { type: "sign_in_wall", reason };
  }
  if (message.type === "notice" && typeof message.message === "string") {
    const failed = failedTabAction(message);
    return failed
      ? { type: "notice", message: message.message, failed }
      : { type: "notice", message: message.message };
  }
  if (message.type === "profile") {
    const status = PROFILE_STATUSES.find((known) => known === message.status);
    if (!status) return null;
    const profile: ChromeBrowserProfile = { status };
    if (typeof message.message === "string" && message.message) profile.message = message.message;
    if (typeof message.started_by_session === "string" && message.started_by_session) {
      profile.startedBySession = message.started_by_session;
    }
    if (message.close_when_done === true) profile.closeWhenDone = true;
    return { type: "profile", profile };
  }
  if (message.type === "state") {
    return {
      type: "state",
      state: {
        url: typeof message.url === "string" ? message.url : "",
        title: typeof message.title === "string" ? message.title : "",
        canGoBack: message.can_go_back === true,
        canGoForward: message.can_go_forward === true,
        loading: message.loading === true,
        tabId: typeof message.tab_id === "string" ? message.tab_id : null,
        tabs: tabsFrom(message.tabs),
        ...(requestAnswersFrom(message) && { requests: requestAnswersFrom(message) }),
        ...(typeof message.opened_by_page === "boolean" && {
          openedByPage: message.opened_by_page,
        }),
      },
    };
  }
  return null;
}

/** Whether a close means the host's browser setup is running, not that the stream failed. */
export function isSettingUpClose(code: number): boolean {
  return code === WS_CLOSE_SETTING_UP;
}

/** Why a connection closed for good; the pane stops dialing. */
export type ChromeBrowserStopReason = "not-configured" | "owner-only" | "refused" | "unsupported";

/**
 * The stop reason for a close code, or null when the connection is worth dialing again.
 *
 * @param wasReady Whether the runner said `ready` on this connection.
 */
export function stopReasonForClose(code: number, wasReady = true): ChromeBrowserStopReason | null {
  if (code === WS_CLOSE_NORMAL && !wasReady) return "unsupported";
  if (code === WS_CLOSE_NOT_CONFIGURED) return "not-configured";
  if (code === WS_CLOSE_OWNER_ONLY) return "owner-only";
  if (code === WS_CLOSE_POLICY_VIOLATION) return "refused";
  return null;
}

/** The session's runner isn't connected; the pane says so and redials slowly. */
export function isRunnerOfflineClose(code: number): boolean {
  return code === WS_CLOSE_RUNNER_OFFLINE;
}

const OFFLINE_REDIAL_BASE_MS = 2_000;
const OFFLINE_REDIAL_MAX_MS = 30_000;

/** Delay before redialing a session whose runner is offline: doubling from 2 s up to 30 s. */
export function offlineRedialDelay(failedAttempts: number): number {
  return Math.min(
    OFFLINE_REDIAL_BASE_MS * 2 ** Math.max(failedAttempts - 1, 0),
    OFFLINE_REDIAL_MAX_MS,
  );
}

interface ModifierKeys {
  altKey: boolean;
  ctrlKey: boolean;
  metaKey: boolean;
  shiftKey: boolean;
}

/** The DevTools protocol's modifier bit mask. */
export function modifierMask(event: ModifierKeys): number {
  return (
    (event.altKey ? 1 : 0) |
    (event.ctrlKey ? 2 : 0) |
    (event.metaKey ? 4 : 0) |
    (event.shiftKey ? 8 : 0)
  );
}

export function mouseButtonName(button: number): MouseButtonName {
  return button === 0 ? "left" : button === 1 ? "middle" : button === 2 ? "right" : "none";
}

interface Size {
  width: number;
  height: number;
}

/** Shape difference tolerated between a frame's header and its picture, for rounding. */
const FRAME_SHAPE_TOLERANCE = 0.02;

/**
 * Whether a frame's picture has the shape its header gives the page, at any pixel density.
 * Chrome can send a backgrounded tab's old picture under the current page size.
 */
export function frameMatchesImage(page: Size, image: Size): boolean {
  if (page.width <= 0 || page.height <= 0 || image.width <= 0 || image.height <= 0) return false;
  const pageShape = page.width / page.height;
  return Math.abs(image.width / image.height - pageShape) <= pageShape * FRAME_SHAPE_TOLERANCE;
}

/** The largest size with the page's aspect ratio that fits the stage. */
export function fitPage(page: Size, stage: Size): Size {
  if (page.width <= 0 || page.height <= 0 || stage.width <= 0 || stage.height <= 0) {
    return { width: 0, height: 0 };
  }
  const scale = Math.min(stage.width / page.width, stage.height / page.height);
  return { width: page.width * scale, height: page.height * scale };
}

/** A pointer position on the drawn canvas, in the page's CSS pixels. */
export function pagePoint(
  client: { x: number; y: number },
  drawn: { left: number; top: number; width: number; height: number },
  page: Size,
): { x: number; y: number } {
  if (drawn.width <= 0 || drawn.height <= 0) return { x: 0, y: 0 };
  return {
    x: ((client.x - drawn.left) * page.width) / drawn.width,
    y: ((client.y - drawn.top) * page.height) / drawn.height,
  };
}

interface KeyLike extends ModifierKeys {
  key: string;
  code: string;
  keyCode: number;
}

/** A key message; a press carries text only when it types a character. */
export function keyMessage(
  event: KeyLike,
  kind: "down" | "up",
): Extract<ChromeBrowserClientMessage, { type: "key" }> {
  const message: Extract<ChromeBrowserClientMessage, { type: "key" }> = {
    type: "key",
    event: kind,
    key: event.key,
    code: event.code,
    key_code: event.keyCode,
    modifiers: modifierMask(event),
  };
  if (kind === "down") {
    // A shortcut such as Ctrl+A must not also type its letter.
    const types = event.key.length === 1 && !event.ctrlKey && !event.metaKey;
    if (types) message.text = event.key;
    else if (event.key === "Enter") message.text = "\r";
  }
  return message;
}

/** The longest start page the host accepts, as for the address bar. */
const MAX_START_URL_CHARS = 8192;

/**
 * The start page to send, normalized, or null when it isn't an http(s) address with a host.
 * Normalizing turns loose forms such as `https:example.com` into `https://example.com/`,
 * which the runner's `navigable_url` also accepts.
 */
export function navigableStartUrl(raw: string): string | null {
  const trimmed = raw.trim();
  if (trimmed.length === 0) return null;
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
  if (!parsed.host) return null;
  return parsed.href.length > MAX_START_URL_CHARS ? null : parsed.href;
}

// A bare domain: letters, digits and hyphens in dot-separated labels, at least two of them.
const SITE_PATTERN =
  /^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/;

/**
 * The site a typed or pasted entry names for copying cookies: a bare lowercase domain. A pasted
 * address is trimmed to its host; null when the entry isn't a site, such as a wildcard or a
 * top-level domain alone. The host checks each site again and has the last word.
 */
export function signInSite(raw: string): string | null {
  const trimmed = raw.trim();
  if (trimmed.length === 0 || trimmed.length > MAX_START_URL_CHARS || trimmed.includes("*")) {
    return null;
  }
  let host: string;
  try {
    const parsed = new URL(
      /^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed) ? trimmed : `https://${trimmed}`,
    );
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    host = parsed.hostname.toLowerCase().replace(/\.$/, "");
  } catch {
    return null;
  }
  return host === "localhost" || SITE_PATTERN.test(host) ? host : null;
}

/** Whether a tab at *url* has nothing open yet, as Chrome opens a new tab. */
export function isNewTabUrl(url: string): boolean {
  return url === "about:blank" || url === "";
}

/** The site of the page at *url*, to suggest copying its sign-ins; null for non-web pages. */
export function pageSite(url: string): string | null {
  return /^https?:\/\//i.test(url.trim()) ? signInSite(url) : null;
}
