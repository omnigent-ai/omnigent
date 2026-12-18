/**
 * The Chrome browser tab's transport to the desktop app's own Mac Chrome. It
 * stands in for the server's attach WebSocket: Electron main speaks the runner's
 * viewer protocol over a MessagePort (`web/electron/src/macChromeViewer.js`), so
 * frames and messages reach the pane as they would from the server, and none of
 * them leave the Mac.
 */

import { getCurrentUserId } from "@/lib/identity";

/** A route-shaped reply from Electron main: the server setup and copy routes' JSON. */
export type MacChromeRouteReply = Record<string, unknown>;

/**
 * The viewer and sign-in part of the desktop bridge's Mac Chrome (`preload.js`), beside the
 * agent part in `@/lib/macChrome`; absent off macOS and in older shells.
 */
export interface MacChromeViewerBridge {
  version: number;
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
  copySignIns: (domains: string[], options?: MacChromeUser) => Promise<MacChromeRouteReply>;
  resetBrowser: (options?: MacChromeUser) => Promise<MacChromeRouteReply>;
}

/** Whose Mac Chrome: each account signed in to a server has its own profile on the Mac. */
export interface MacChromeUser {
  userId?: string;
}

/** The account this page is signed in as, as the agent relay names it. */
export function macChromeUser(): MacChromeUser {
  return { userId: getCurrentUserId() ?? "local" };
}

/** The subset of a WebSocket the pane uses, which `MacChromeLocalSocket` also provides. */
export interface ChromeBrowserSocket {
  readonly readyState: number;
  binaryType: BinaryType;
  send: (data: string) => void;
  close: (code?: number) => void;
  addEventListener: ((type: "message", listener: (event: MessageEvent) => void) => void) &
    ((type: "close", listener: (event: CloseEvent) => void) => void);
}

const PORT_MESSAGE = "omnigent:mac-chrome-viewer-port";
const SOCKET_CONNECTING = 0;
const SOCKET_OPEN = 1;
const SOCKET_CLOSED = 3;
/** The pane reconnects after this, as after a dropped server attach. */
export const MAC_CHROME_CLOSE_FAILED = 1011;
/** The Mac's Chrome is open in a sign-in window; attach again once it closes. */
export const MAC_CHROME_CLOSE_SETTING_UP = 4409;
/** Main posts the port right after its reply; this long without it means it's lost. */
const PORT_WAIT_MS = 5_000;

/** The desktop's Mac Chrome viewer bridge, or null on other shells, platforms and older builds. */
export function macChromeViewerBridge(): MacChromeViewerBridge | null {
  const desktop = (window as { omnigentDesktop?: { macChrome?: Partial<MacChromeViewerBridge> } })
    .omnigentDesktop;
  const bridge = desktop?.macChrome;
  return bridge && typeof bridge.attachViewer === "function"
    ? (bridge as MacChromeViewerBridge)
    : null;
}

// The preload re-posts each viewer port to the window, since contextBridge can't carry ports.
const arrivedPorts = new Map<string, MessagePort>();
const portWaiters = new Map<string, (port: MessagePort) => void>();
// Attaches this page gave up waiting for: a port that still comes is closed, which ends its viewer.
const abandonedAttaches = new Set<string>();
let listening = false;

function listenForPorts(): void {
  if (listening) return;
  listening = true;
  window.addEventListener("message", (event) => {
    if (event.source !== window || event.data?.type !== PORT_MESSAGE) return;
    const attachId: unknown = event.data.attachId;
    const port = event.ports[0];
    if (typeof attachId !== "string" || !port) return;
    if (abandonedAttaches.delete(attachId)) {
      port.close();
      return;
    }
    const waiter = portWaiters.get(attachId);
    if (waiter) {
      portWaiters.delete(attachId);
      waiter(port);
    } else {
      arrivedPorts.set(attachId, port);
    }
  });
}

function viewerPort(attachId: string): Promise<MessagePort> {
  const arrived = arrivedPorts.get(attachId);
  if (arrived) {
    arrivedPorts.delete(attachId);
    return Promise.resolve(arrived);
  }
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      portWaiters.delete(attachId);
      abandonedAttaches.add(attachId);
      reject(new Error("The desktop app didn't hand over the Chrome view."));
    }, PORT_WAIT_MS);
    portWaiters.set(attachId, (port) => {
      clearTimeout(timer);
      resolve(port);
    });
  });
}

/** Electron main's close of the view, which it posts before closing the port. */
function closeOf(data: unknown): { code: number; reason: string } | null {
  if (typeof data !== "object" || data === null) return null;
  const message = data as { macChromeClose?: unknown; code?: unknown; reason?: unknown };
  if (message.macChromeClose !== true) return null;
  return {
    code: typeof message.code === "number" ? message.code : MAC_CHROME_CLOSE_FAILED,
    reason: typeof message.reason === "string" ? message.reason : "",
  };
}

/** A WebSocket-shaped view of the session's tabs in the desktop's Mac Chrome. */
export class MacChromeLocalSocket implements ChromeBrowserSocket {
  readyState = SOCKET_CONNECTING;
  binaryType: BinaryType = "arraybuffer";
  private readonly bridge: MacChromeViewerBridge | null;
  private readonly events = new EventTarget();
  private port: MessagePort | null = null;
  private closed = false;

  constructor(
    sessionId: string,
    bridge: MacChromeViewerBridge | null = macChromeViewerBridge(),
    viewport?: { width: number; height: number },
  ) {
    this.bridge = bridge;
    listenForPorts();
    // After the caller has added its listeners, so even an immediate failure is heard.
    void Promise.resolve().then(() => this.open(sessionId, viewport));
  }

  addEventListener(type: "message", listener: (event: MessageEvent) => void): void;
  addEventListener(type: "close", listener: (event: CloseEvent) => void): void;
  addEventListener(type: "message" | "close", listener: (event: never) => void): void {
    this.events.addEventListener(type, listener as unknown as EventListener);
  }

  private dispatchEvent(event: Event): void {
    this.events.dispatchEvent(event);
  }

  private async open(
    sessionId: string,
    viewport: { width: number; height: number } | undefined,
  ): Promise<void> {
    try {
      if (!this.bridge) throw new Error("This desktop app can't run a Mac Chrome.");
      const reply = await this.bridge.attachViewer(
        sessionId,
        viewport && viewport.width > 0 && viewport.height > 0 ? viewport : undefined,
        macChromeUser(),
      );
      if (reply.status === "setting_up") {
        this.finish(MAC_CHROME_CLOSE_SETTING_UP, "Signing in");
        return;
      }
      if (reply.status !== "ok" || typeof reply.attachId !== "string") {
        throw new Error(reply.error ?? "Your Mac's Chrome didn't start.");
      }
      const port = await viewerPort(reply.attachId);
      if (this.closed) {
        port.close();
        return;
      }
      this.port = port;
      this.readyState = SOCKET_OPEN;
      port.onmessage = (event) => this.receive(event.data);
      port.start();
    } catch (error) {
      this.finish(MAC_CHROME_CLOSE_FAILED, error instanceof Error ? error.message : String(error));
    }
  }

  private receive(data: unknown): void {
    if (this.closed) return;
    // Not `instanceof`: a port can hand over an ArrayBuffer of another realm.
    if (
      typeof data === "string" ||
      Object.prototype.toString.call(data) === "[object ArrayBuffer]"
    ) {
      this.dispatchEvent(new MessageEvent("message", { data }));
      return;
    }
    const closing = closeOf(data);
    if (closing) this.finish(closing.code, closing.reason);
  }

  send(data: string): void {
    if (this.readyState === SOCKET_OPEN) this.port?.postMessage(data);
  }

  close(code = 1000): void {
    this.finish(code, "");
  }

  private finish(code: number, reason: string): void {
    if (this.closed) return;
    this.closed = true;
    this.readyState = SOCKET_CLOSED;
    this.port?.close();
    this.port = null;
    this.dispatchEvent(new CloseEvent("close", { code, reason }));
  }
}
