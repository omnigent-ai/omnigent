/**
 * POC: the Chrome browser tab's transport to the desktop app's own Mac Chrome.
 * It stands in for the attach WebSocket: Electron main speaks the runner's
 * viewer protocol over a MessagePort (`web/electron/src/macChromeViewer.js`),
 * so frames and messages reach the pane exactly as they would from the server.
 */

import { authenticatedFetch } from "@/lib/identity";

export interface MacChromeAgentRequest {
  sessionId: string;
  op: "navigate" | "screenshot" | "perform";
  deadlineAt: number;
  url?: string;
  action?: string;
  params?: Record<string, unknown>;
}

export interface MacChromeAgentResult {
  ok: boolean;
  error?: string;
  result?: string;
  dataUrl?: string;
}

/** The desktop bridge's Mac Chrome surface (`preload.js`); absent on other shells. */
export interface MacChromeBridge {
  version: number;
  deviceId: () => Promise<string>;
  consent: (sessionId: string, options?: { ask?: boolean }) => Promise<boolean>;
  agent: (request: MacChromeAgentRequest) => Promise<MacChromeAgentResult>;
  attachViewer: (sessionId: string) => Promise<{ attachId: string }>;
  signIn: (url?: string) => Promise<{ ok: boolean; error?: string }>;
}

const PORT_MESSAGE = "omnigent:mac-chrome-viewer-port";
/** The runner's "no Chrome is set up on this host" close. */
const WS_CLOSE_NOT_CONFIGURED = 4404;
/** The session's runner isn't connected; the Mac's Chrome needs no runner. */
const WS_CLOSE_RUNNER_OFFLINE = 4503;
const WS_OPEN = 1;
const WS_CLOSED = 3;

export function macChromeBridge(): MacChromeBridge | null {
  const desktop = (window as { omnigentDesktop?: { macChrome?: MacChromeBridge } }).omnigentDesktop;
  const bridge = desktop?.macChrome;
  return bridge && typeof bridge.attachViewer === "function" ? bridge : null;
}

/** Whether a server attach that closed with `code` should fall back to the Mac's Chrome. */
export function shouldUseMacChrome(code: number): boolean {
  // POC: a runner that's offline may come back with a host Chrome, which would then not win.
  return (
    (code === WS_CLOSE_NOT_CONFIGURED || code === WS_CLOSE_RUNNER_OFFLINE) &&
    macChromeBridge() !== null
  );
}

// Known once the bridge answers, so event listeners can decide synchronously.
let thisDeviceId: string | null = null;
void macChromeBridge()
  ?.deviceId()
  .then((id) => {
    thisDeviceId = id;
  })
  .catch(() => {});

/** Whether this desktop runs the action on its Mac Chrome, rather than the embedded browser. */
export function runsOnThisMacChrome(event: {
  macChromeEligible?: boolean;
  boundDevice?: string | null;
}): boolean {
  return (
    event.macChromeEligible === true && thisDeviceId !== null && event.boundDevice === thisDeviceId
  );
}

// The preload re-posts each viewer port to the window, since contextBridge can't carry ports.
const arrivedPorts = new Map<string, MessagePort>();
const portWaiters = new Map<string, (port: MessagePort) => void>();
window.addEventListener("message", (event) => {
  if (event.source !== window || event.data?.type !== PORT_MESSAGE) return;
  const attachId = event.data.attachId;
  const port = event.ports[0];
  if (typeof attachId !== "string" || !port) return;
  const waiter = portWaiters.get(attachId);
  if (waiter) {
    portWaiters.delete(attachId);
    waiter(port);
  } else {
    arrivedPorts.set(attachId, port);
  }
});

function viewerPort(attachId: string): Promise<MessagePort> {
  const arrived = arrivedPorts.get(attachId);
  if (arrived) {
    arrivedPorts.delete(attachId);
    return Promise.resolve(arrived);
  }
  return new Promise((resolve) => {
    portWaiters.set(attachId, resolve);
  });
}

/** Bind the session's Chrome browser to this desktop, so its agent's actions come here. */
export async function bindSessionToThisDesktop(sessionId: string, deviceId: string): Promise<void> {
  const response = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/resources/chrome_browser/desktop`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ device_id: deviceId }),
    },
  );
  if (!response.ok)
    throw new Error(`Binding the session to this desktop failed (${response.status})`);
}

/** The subset of a WebSocket the pane uses, over the desktop's viewer port. */
export class MacChromeLocalSocket extends EventTarget {
  readyState = 0;
  binaryType = "arraybuffer";
  private port: MessagePort | null = null;
  private closed = false;

  constructor(sessionId: string) {
    super();
    void this.open(sessionId);
  }

  private async open(sessionId: string): Promise<void> {
    try {
      const bridge = macChromeBridge();
      if (!bridge) throw new Error("This desktop app can't run a Mac Chrome");
      // Asked here, not on the agent's first action: the server waits only 2 s for a claim.
      if (!(await bridge.consent(sessionId))) {
        throw new Error("This session's agent may not use your Mac's Chrome");
      }
      const deviceId = await bridge.deviceId();
      await bindSessionToThisDesktop(sessionId, deviceId);
      const { attachId } = await bridge.attachViewer(sessionId);
      const port = await viewerPort(attachId);
      if (this.closed) {
        port.close();
        return;
      }
      this.port = port;
      this.readyState = WS_OPEN;
      port.onmessage = (event) => this.receive(event.data);
      port.start();
    } catch (error) {
      console.warn("Mac Chrome local view failed:", error);
      this.finish(1011, error instanceof Error ? error.message : String(error));
    }
  }

  private receive(data: unknown): void {
    if (this.closed) return;
    if (typeof data === "string" || data instanceof ArrayBuffer) {
      this.dispatchEvent(new MessageEvent("message", { data }));
    } else if (ArrayBuffer.isView(data)) {
      const bytes = data as Uint8Array;
      const copy = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
      this.dispatchEvent(new MessageEvent("message", { data: copy }));
    } else if (
      data &&
      typeof data === "object" &&
      (data as { macChromeClose?: boolean }).macChromeClose
    ) {
      const { code, reason } = data as { code?: number; reason?: string };
      this.finish(code ?? 1011, reason ?? "");
    }
  }

  send(data: string): void {
    if (this.readyState === WS_OPEN) this.port?.postMessage(data);
  }

  close(code = 1000): void {
    this.finish(code, "");
  }

  private finish(code: number, reason: string): void {
    if (this.closed) return;
    this.closed = true;
    this.readyState = WS_CLOSED;
    this.port?.close();
    this.dispatchEvent(new CloseEvent("close", { code, reason }));
  }
}
