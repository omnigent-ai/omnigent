/**
 * Whether the Chrome browser tab shows the desktop's Mac Chrome once the
 * server's attach says the session's host has none. It fails closed: only the
 * owner's own read of the session's binding, on a Mac that can run Chrome, shows
 * this Mac's Chrome. (The tab also shows it, without asking, for a session whose
 * agent acts there; see `macChromeAgentSessions.ts`.)
 */

import {
  bindSession,
  bindSessionIfUnbound,
  macChromeDeviceId,
  type MacChromeViewerBridge,
  readSessionBinding,
  type SessionBindingRead,
} from "@/lib/macChrome";

export type MacChromeChoice =
  /** Show this desktop's Mac Chrome; `bind`: bind the session here first. */
  | { kind: "mac"; bind: boolean }
  /** The session runs in the desktop app on another Mac; `canTakeOver` offers to move it here. */
  | { kind: "elsewhere"; canTakeOver: boolean }
  /** This Mac can't run Chrome (`reason`, e.g. `chrome_not_installed`). */
  | { kind: "unavailable"; reason: string }
  /** The binding couldn't be read or written just now; ask again shortly. */
  | { kind: "retry" }
  /** No Mac Chrome for this session: the host's own "no Chrome browser" message stands. */
  | { kind: "none" };

export interface MacChromeFacts {
  binding: SessionBindingRead;
  /** This pane can show a Mac Chrome: a viewer bridge, and not a view-only pane. */
  canShow: boolean;
  /** This desktop's device id; null without agent routing to bind for. */
  device: string | null;
  /** Whether this Mac can run Chrome; null when unknown (a shell too old to say). */
  available: { ok: boolean; reason?: string } | null;
}

/** The choice for the facts; pure, so every combination is tested directly. */
export function decideMacChrome({
  binding,
  canShow,
  device,
  available,
}: MacChromeFacts): MacChromeChoice {
  if (binding.kind === "refused") return { kind: "none" };
  const runsHere = available?.ok !== false;
  if (!canShow) {
    // A desktop that runs the session's agent but can't show it says nothing of another Mac.
    return binding.kind === "bound" && binding.deviceId !== device
      ? { kind: "elsewhere", canTakeOver: false }
      : { kind: "none" };
  }
  if (binding.kind === "error") return { kind: "retry" };
  if (binding.kind === "bound" && binding.deviceId !== device) {
    // Moving it is the user's choice, and only to a Mac that can run Chrome.
    return { kind: "elsewhere", canTakeOver: device !== null && runsHere };
  }
  if (!runsHere) return { kind: "unavailable", reason: available?.reason ?? "unavailable" };
  // Without its own id this desktop can't be bound, so the agent would never reach its Chrome.
  if (device === null) return { kind: "retry" };
  return { kind: "mac", bind: binding.kind === "unbound" };
}

async function thisDeviceId(): Promise<string | null> {
  try {
    return await macChromeDeviceId();
  } catch {
    return null;
  }
}

async function chromeAvailable(
  bridge: MacChromeViewerBridge | null,
): Promise<{ ok: boolean; reason?: string } | null> {
  if (!bridge?.available) return null;
  try {
    return await bridge.available();
  } catch {
    return null;
  }
}

/** Read the facts, decide, and bind the session here when the choice says so. */
export async function chooseMacChrome({
  sessionId,
  bridge,
  readOnly,
}: {
  sessionId: string;
  bridge: MacChromeViewerBridge | null;
  readOnly: boolean;
}): Promise<MacChromeChoice> {
  const canShow = bridge !== null && !readOnly;
  const [binding, device, available] = await Promise.all([
    readSessionBinding(sessionId),
    thisDeviceId(),
    canShow ? chromeAvailable(bridge) : Promise.resolve(null),
  ]);
  const choice = decideMacChrome({ binding, canShow, device, available });
  // Opening the tab here binds the session's agent to this Mac; a failed bind is asked again,
  // as the pane would otherwise show a Chrome the agent never reaches. Only while no other
  // Mac holds it: one another Mac took meanwhile shows that Mac's card on the read again.
  if (choice.kind === "mac" && choice.bind && device !== null) {
    const bound = await bindSessionIfUnbound(sessionId, device);
    // A server without the conditional bind binds as it always did, at the user's opening.
    const took =
      bound.kind === "bound" ||
      (bound.kind === "unsupported" && (await bindSession(sessionId, device)));
    if (!took) return { kind: "retry" };
  }
  return choice;
}

/** Whether the server binds the session to this desktop now; false when it can't be told. */
export async function sessionBoundToThisMac(sessionId: string): Promise<boolean> {
  const [binding, device] = await Promise.all([readSessionBinding(sessionId), thisDeviceId()]);
  return binding.kind === "bound" && device !== null && binding.deviceId === device;
}

/** Move the session's Chrome browser to this desktop, at the user's request; whether it did. */
export async function takeOverOnThisMac(sessionId: string): Promise<boolean> {
  const device = await thisDeviceId();
  return device !== null && (await bindSession(sessionId, device));
}
