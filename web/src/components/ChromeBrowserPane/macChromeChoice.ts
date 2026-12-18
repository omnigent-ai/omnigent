/**
 * Whether the Chrome browser tab shows the desktop's Mac Chrome. The session
 * host's Chrome always wins: the pane asks this only once the server's attach
 * says the host has none (or its runner is offline).
 */

import { bindSession, macChromeDeviceId, sessionBinding } from "@/lib/macChrome";
import type { MacChromeViewerBridge } from "./macChromeLocalSocket";

export type MacChromeChoice =
  /** Show this desktop's Mac Chrome, bound to this device when the server binds sessions. */
  | { kind: "mac" }
  /** The session runs in the desktop app on another Mac; `canTakeOver` offers to move it here. */
  | { kind: "elsewhere"; canTakeOver: boolean }
  /** No Mac Chrome for this session: the pane says what it says today. */
  | { kind: "none" };

export interface MacChromeChoiceInput {
  sessionId: string;
  bridge: MacChromeViewerBridge | null;
  readOnly: boolean;
  /** Why the host's Chrome can't be shown: it has none, or its runner is offline. */
  hostReason: "not-configured" | "offline";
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
  // Only the owner may read the binding; anyone else gets `undefined`, and today's message.
  const bound = await sessionBinding(sessionId);
  if (!bridge || readOnly) {
    return typeof bound === "string" ? { kind: "elsewhere", canTakeOver: false } : { kind: "none" };
  }
  const device = await thisDeviceId();
  if (hostReason === "offline") {
    // A runner that comes back may bring a host Chrome; only a session already here stays here.
    return device !== null && bound === device ? { kind: "mac" } : { kind: "none" };
  }
  if (typeof bound === "string" && bound !== device) {
    return { kind: "elsewhere", canTakeOver: device !== null };
  }
  // Opening the tab here is what binds the session's agent to this Mac.
  if (bound === null && device !== null) await bindSession(sessionId, device);
  return { kind: "mac" };
}

/** Move the session's Chrome browser to this desktop; resolves whether it did. */
export async function takeOverOnThisMac(sessionId: string): Promise<boolean> {
  const device = await thisDeviceId();
  return device !== null && (await bindSession(sessionId, device));
}
