/**
 * Whether the Chrome browser tab shows the desktop's Mac Chrome. The session
 * host's Chrome always wins: the pane asks this only once the server's attach
 * says the host has none (or its runner is offline). It fails closed: only the
 * owner's own read of the session's binding can show this Mac's Chrome.
 */

import { authenticatedFetch } from "@/lib/identity";
import { bindSession, macChromeDeviceId } from "@/lib/macChrome";
import type { MacChromeViewerBridge } from "./macChromeLocalSocket";

export type MacChromeChoice =
  /** Show this desktop's Mac Chrome, bound to this device when it can bind. */
  | { kind: "mac" }
  /** The session runs in the desktop app on another Mac; `canTakeOver` offers to move it here. */
  | { kind: "elsewhere"; canTakeOver: boolean }
  /** The binding couldn't be read just now; ask again shortly. */
  | { kind: "retry" }
  /** No Mac Chrome for this session: the pane says what it says today. */
  | { kind: "none" };

export interface MacChromeChoiceInput {
  sessionId: string;
  bridge: MacChromeViewerBridge | null;
  readOnly: boolean;
  /** Why the host's Chrome can't be shown: it has none, or its runner is offline. */
  hostReason: "not-configured" | "offline";
}

/**
 * The owner's read of the session's binding: a device id or `null` (unbound); `refused` when
 * this user may not read it or the server has no binding route; `error` when it couldn't be
 * read just now. `sessionBinding` in `@/lib/macChrome` folds the last two together.
 */
export type BindingRead = string | null | "refused" | "error";

export async function readSessionBinding(sessionId: string): Promise<BindingRead> {
  let response: Response;
  try {
    response = await authenticatedFetch(
      `/v1/sessions/${encodeURIComponent(sessionId)}/resources/chrome_browser/desktop`,
    );
  } catch {
    return "error";
  }
  // 403: not the owner, admins included. 404: no such session, or no binding on this server.
  if (response.status === 401 || response.status === 403 || response.status === 404) {
    return "refused";
  }
  if (!response.ok) return "error";
  const body: unknown = await response.json().catch(() => undefined);
  if (typeof body !== "object" || body === null) return "error";
  const deviceId = (body as { device_id?: unknown }).device_id;
  if (deviceId === null || deviceId === undefined) return null;
  return typeof deviceId === "string" && deviceId ? deviceId : "error";
}

/** This desktop's device id, or null when its shell has no agent routing to bind for. */
async function thisDeviceId(): Promise<string | null> {
  try {
    return await macChromeDeviceId();
  } catch {
    return null;
  }
}

export async function chooseMacChrome({
  sessionId,
  bridge,
  readOnly,
  hostReason,
}: MacChromeChoiceInput): Promise<MacChromeChoice> {
  const bound = await readSessionBinding(sessionId);
  if (bound === "refused") return { kind: "none" };
  if (!bridge || readOnly) {
    if (typeof bound !== "string" || bound === "error") return { kind: "none" };
    // A desktop that runs the session's agent but can't show it says nothing of another Mac.
    return bound === (await thisDeviceId())
      ? { kind: "none" }
      : { kind: "elsewhere", canTakeOver: false };
  }
  if (bound === "error") return { kind: "retry" };
  const device = await thisDeviceId();
  if (hostReason === "offline") {
    // A runner that comes back may bring a host Chrome; only a session already here stays here.
    return device !== null && bound === device ? { kind: "mac" } : { kind: "none" };
  }
  if (typeof bound === "string" && bound !== device) {
    return { kind: "elsewhere", canTakeOver: device !== null };
  }
  // Opening the tab here is what binds the session's agent to this Mac; a failed bind is retried,
  // as the pane would otherwise show a Chrome the agent never reaches.
  if (bound === null && device !== null && !(await bindSession(sessionId, device))) {
    return { kind: "retry" };
  }
  return { kind: "mac" };
}

/** Move the session's Chrome browser to this desktop; resolves whether it did. */
export async function takeOverOnThisMac(sessionId: string): Promise<boolean> {
  const device = await thisDeviceId();
  return device !== null && (await bindSession(sessionId, device));
}
