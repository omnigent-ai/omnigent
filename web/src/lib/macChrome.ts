/**
 * The desktop app's own Chrome on the Mac (`web/electron/src/macChromeHost.js`):
 * the bridge's feature detection, this device's id, and the server's binding of
 * a session to the desktop that runs its agent's browser actions.
 */

import { authenticatedFetch, getCurrentUserId } from "@/lib/identity";
import type { BrowserHostOptions } from "@/lib/nativeBridge";

export interface MacChromeAgentRequest {
  sessionId: string;
  /** The server's lease for this action: its id and the claim token this device won. */
  actionId: string;
  claimToken: string;
  /** Which of the server's users this window is, for that user's own Chrome profile. */
  userId: string;
  /** Counts the calls one action makes, so main runs each once. */
  step?: number;
  op: "navigate" | "screenshot" | "perform" | "tabs";
  deadlineAt: number;
  /** The session's host, only for a shell without `loopbackAnyHost`, which decides localhost by it. */
  hostOptions?: BrowserHostOptions;
  url?: string;
  action?: string;
  params?: Record<string, unknown>;
}

export interface MacChromeAgentResult {
  ok: boolean;
  error?: string;
  result?: string;
  dataUrl?: string;
  data?: Record<string, unknown>;
  /** Chrome can't run on this Mac (not installed, say): the embedded browser should. */
  unavailable?: boolean;
  /** Something the agent should hear, such as a dialog the page showed that was dismissed. */
  notice?: string;
}

/** Only main's own dialog (`ask`) can allow; `revoke` takes it back. */
export type MacChromeConsentOp = "get" | "ask" | "revoke";

/** The desktop bridge's Mac Chrome surface (`preload.js`); absent off macOS and in older shells. */
export interface MacChromeBridge {
  version: number;
  deviceId: () => Promise<string>;
  /** `get` answers `true`, `false` or `null` (not asked); `ask` shows the dialog unless answered. */
  consent: (
    sessionId: string,
    op: MacChromeConsentOp,
    options?: { sessionTitle?: string; again?: boolean },
  ) => Promise<boolean | null>;
  agent: (request: MacChromeAgentRequest) => Promise<MacChromeAgentResult>;
  /** Whether Chrome can run here, without launching it; absent in the first shells with the bridge. */
  available?: () => Promise<{ ok: boolean; reason?: string }>;
  /**
   * The Mac's loopback is open to every session, and main needs nothing of the session's host.
   * Absent in older shells, which decide localhost by the host the relay sends.
   */
  loopbackAnyHost?: boolean;
}

function isMacChromeBridge(value: unknown): value is MacChromeBridge {
  if (!value || typeof value !== "object") return false;
  const bridge = value as Partial<MacChromeBridge>;
  return (
    typeof bridge.deviceId === "function" &&
    typeof bridge.consent === "function" &&
    typeof bridge.agent === "function"
  );
}

export function macChromeBridge(): MacChromeBridge | null {
  if (typeof window === "undefined") return null;
  const desktop = (window as { omnigentDesktop?: { macChrome?: unknown } }).omnigentDesktop;
  const candidate = desktop?.macChrome;
  return isMacChromeBridge(candidate) ? candidate : null;
}

let knownDeviceId: string | null = null;

/** This desktop's device id, or null without a Mac Chrome bridge. */
export async function macChromeDeviceId(): Promise<string | null> {
  if (knownDeviceId) return knownDeviceId;
  const bridge = macChromeBridge();
  if (!bridge) return null;
  knownDeviceId = await bridge.deviceId();
  return knownDeviceId;
}

/**
 * Whether the relay decides where this action runs: a desktop's Mac Chrome may, the
 * bound one's or, for a session no desktop runs yet, this one's once its owner allows it.
 * It says which once it has the claim: `onMacChromeAction` for the Mac's Chrome,
 * `onEmbeddedFallback` for the embedded browser, so nothing else predicts it.
 */
export function routedByRelay(event: {
  macChromeEligible?: boolean;
  boundDevice?: string | null;
}): boolean {
  if (event.macChromeEligible !== true) return false;
  return typeof event.boundDevice === "string" || macChromeBridge() !== null;
}

type MacChromeActionListener = (sessionId: string, action: string) => void;
const macChromeActionListeners = new Set<MacChromeActionListener>();

/** Tell listeners the Mac's Chrome is about to run an agent action (it was allowed and claimed). */
export function notifyMacChromeAction(sessionId: string, action: string): void {
  for (const listener of macChromeActionListeners) {
    try {
      listener(sessionId, action);
    } catch (error) {
      console.warn("[mac-chrome] action listener failed", error);
    }
  }
}

/** Hear each agent action the Mac's Chrome runs, e.g. to show its Chrome browser tab. */
export function onMacChromeAction(listener: MacChromeActionListener): () => void {
  macChromeActionListeners.add(listener);
  return () => {
    macChromeActionListeners.delete(listener);
  };
}

type EmbeddedFallbackListener = (sessionId: string, action: string) => void;
const embeddedFallbackListeners = new Set<EmbeddedFallbackListener>();

/**
 * Tell listeners the embedded browser is about to run an action the relay routed (a
 * "Don't Allow", a refused claim, no Chrome, another desktop's that never claimed it):
 * what skipped showing the Browser pane for it shows it now, as for any embedded action.
 */
export function noteEmbeddedFallback(sessionId: string, action: string): void {
  for (const listener of embeddedFallbackListeners) {
    try {
      listener(sessionId, action);
    } catch (error) {
      console.warn("[mac-chrome] fallback listener failed", error);
    }
  }
}

export function onEmbeddedFallback(listener: EmbeddedFallbackListener): () => void {
  embeddedFallbackListeners.add(listener);
  return () => {
    embeddedFallbackListeners.delete(listener);
  };
}

// Sessions whose agent the user stopped using this Mac's Chrome, in this window.
const revokedSessions = new Set<string>();

/** What the agent hears for an action of a session the user stopped using this Mac's Chrome. */
export const MAC_CHROME_REVOKED_ERROR =
  "this session's agent no longer has access to your Mac's Chrome; it can be allowed again from the Chrome browser tab's ⋯ menu";

/**
 * Record that the user stopped (true) or let again (false) the session's agent use this Mac's
 * Chrome. A stopped session's actions are refused at once, without asking, until it's let again;
 * after a reload, its next action asks again.
 */
export function noteMacChromeRevoked(sessionId: string, revoked: boolean): void {
  if (revoked) revokedSessions.add(sessionId);
  else revokedSessions.delete(sessionId);
}

/** Whether the user stopped the session's agent using this Mac's Chrome, in this window. */
export function macChromeRevoked(sessionId: string): boolean {
  return revokedSessions.has(sessionId);
}

function bindingPath(sessionId: string): string {
  return `/v1/sessions/${encodeURIComponent(sessionId)}/resources/chrome_browser/desktop`;
}

/**
 * The owner's read of the session's binding. `refused`: this user may not read it, or the server
 * has no binding route (401, 403, 404). `error`: it couldn't be read just now.
 */
export type SessionBindingRead =
  | { kind: "bound"; deviceId: string }
  | { kind: "unbound" }
  | { kind: "refused" }
  | { kind: "error" };

export async function readSessionBinding(sessionId: string): Promise<SessionBindingRead> {
  let response: Response;
  try {
    response = await authenticatedFetch(bindingPath(sessionId));
  } catch {
    return { kind: "error" };
  }
  if (response.status === 401 || response.status === 403 || response.status === 404) {
    return { kind: "refused" };
  }
  if (!response.ok) return { kind: "error" };
  const body: unknown = await response.json().catch(() => undefined);
  if (typeof body !== "object" || body === null) return { kind: "error" };
  const deviceId = (body as { device_id?: unknown }).device_id;
  if (deviceId === null || deviceId === undefined) return { kind: "unbound" };
  return typeof deviceId === "string" && deviceId ? { kind: "bound", deviceId } : { kind: "error" };
}

/**
 * The device the session's Chrome browser is bound to: a device id, `null` when
 * unbound, or `undefined` when this user can't bind it (not the owner, or the
 * server has no Chrome browser).
 */
export async function sessionBinding(sessionId: string): Promise<string | null | undefined> {
  const read = await readSessionBinding(sessionId);
  if (read.kind === "bound") return read.deviceId;
  return read.kind === "unbound" ? null : undefined;
}

/** Bind (or, with `null`, unbind) the session's Chrome browser to a device; true when it took. */
export async function bindSession(sessionId: string, deviceId: string | null): Promise<boolean> {
  try {
    const response = await authenticatedFetch(bindingPath(sessionId), {
      method: "PUT",
      retryRateLimited: true,
      // A newer binding supersedes a refused one still retrying, which would undo it.
      replaces: `session:${sessionId}:chrome_browser_desktop`,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ device_id: deviceId }),
    });
    return response.ok;
  } catch {
    return false;
  }
}

/**
 * A bind that takes only an unbound session. `bound`: this device holds it now, under
 * `generation` (a bind of its own, or one this device already had). `taken`: another
 * device is bound (409), and the session stays as it is. `unsupported`: the server has no
 * such bind (404, as an older one answers), and nothing was written. `error`: it didn't
 * take, or couldn't be told.
 */
export type BindIfUnbound =
  { kind: "bound"; generation: string } | { kind: "taken" | "unsupported" | "error" };

/**
 * Bind the session's Chrome browser to a device only while no other device is bound, in
 * one write on the server: what the desktop does on its own, which must never move a
 * session the user bound elsewhere since it looked. Its own route, so a server without it
 * refuses rather than bind regardless. Moving a bound session is `bindSession`'s.
 */
export async function bindSessionIfUnbound(
  sessionId: string,
  deviceId: string,
): Promise<BindIfUnbound> {
  let response: Response;
  try {
    response = await authenticatedFetch(`${bindingPath(sessionId)}/bind_if_unbound`, {
      method: "POST",
      // Safe to resend: it binds only a session no other device holds.
      retryRateLimited: true,
      // The user's own choice of a device, made meanwhile, supersedes it.
      replaces: `session:${sessionId}:chrome_browser_desktop`,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ device_id: deviceId }),
    });
  } catch {
    return { kind: "error" };
  }
  if (response.status === 409) return { kind: "taken" };
  if (response.status === 404 || response.status === 405) return { kind: "unsupported" };
  if (!response.ok) return { kind: "error" };
  const body: unknown = await response.json().catch(() => undefined);
  const generation = (body as { generation?: unknown } | undefined)?.generation;
  return typeof generation === "string" && generation
    ? { kind: "bound", generation }
    : { kind: "error" };
}

/** A route-shaped reply from Electron main: the server setup and copy routes' JSON. */
export type MacChromeRouteReply = Record<string, unknown>;

/** Whose Mac Chrome: each account signed in to a server has its own profile on the Mac. */
export interface MacChromeUser {
  userId?: string;
}

/**
 * The Chrome browser tab's part of the bridge (`macChromeViewerIpc.js`): its local view and the
 * ⋯ menu's sign-ins. Absent from shells with only the agent part.
 */
export interface MacChromeViewerBridge extends MacChromeBridge {
  /** `viewport`: the pane's size in CSS pixels, so the first picture is laid out for it. */
  attachViewer: (
    sessionId: string,
    viewport?: { width: number; height: number },
    options?: MacChromeUser,
  ) => Promise<{ status: string; attachId?: string; error?: string }>;
  signInStatus: (options?: MacChromeUser) => Promise<MacChromeRouteReply>;
  signIn: (startUrl?: string, options?: MacChromeUser) => Promise<MacChromeRouteReply>;
  cancelSignIn: (options?: MacChromeUser) => Promise<MacChromeRouteReply>;
  previewCopySignIns: (domains: string[], options?: MacChromeUser) => Promise<MacChromeRouteReply>;
  /** Whether `copySignIns` takes `all`; absent from shells that predate it. */
  copyAllSites?: boolean;
  /** `all`: every site in the user's Chrome; `domains` is then ignored. */
  copySignIns: (
    domains: string[],
    options?: MacChromeUser & { all?: boolean },
  ) => Promise<MacChromeRouteReply>;
  resetBrowser: (options?: MacChromeUser) => Promise<MacChromeRouteReply>;
  /**
   * Open a host Chrome's Okta Verify link on this Mac: main takes that scheme alone, at most
   * every few seconds. Absent from shells that predate it.
   */
  openOktaVerify?: (url: string) => Promise<{ status: string }>;
}

/** The bridge with its Chrome browser tab part, or null where the shell has none. */
export function macChromeViewerBridge(): MacChromeViewerBridge | null {
  const bridge = macChromeBridge();
  return bridge !== null &&
    typeof (bridge as Partial<MacChromeViewerBridge>).attachViewer === "function"
    ? (bridge as MacChromeViewerBridge)
    : null;
}

/** The account this page is signed in as, as the agent relay names it. */
export function macChromeUser(): MacChromeUser {
  return { userId: getCurrentUserId() ?? "local" };
}
