/** Close codes of the host desktop viewer's attach socket (`omnigent/server/desktop_viewer.py`). */

export const WS_CLOSE_DESKTOP_WRONG_REPLICA = 4400;
export const WS_CLOSE_DESKTOP_RETRY = 4408;
export const WS_CLOSE_DESKTOP_FELL_BEHIND = 4413;
export const WS_CLOSE_DESKTOP_BUSY = 4429;
export const WS_CLOSE_DESKTOP_UNSUPPORTED = 4501;
export const WS_CLOSE_DESKTOP_VNC_UNREACHABLE = 4502;
export const WS_CLOSE_DESKTOP_HOST_OFFLINE = 4503;

/** Path of a host's desktop attach socket, slice-keyed to the replica holding its tunnel. */
export function desktopAttachPath(hostId: string): string {
  const id = encodeURIComponent(hostId);
  return `/v1/hosts/${id}/desktop/attach?omnigent_slice_key=${id}`;
}

export type DesktopCloseKind =
  "retry" | "wrong-replica" | "host-offline" | "unsupported" | "vnc-unreachable" | "disconnected";

export interface DesktopCloseState {
  kind: DesktopCloseKind;
  message: string;
}

/** What the pane shows, or does, after the attach socket closes with *code*. */
export function desktopCloseState(code: number, reason: string): DesktopCloseState {
  switch (code) {
    case WS_CLOSE_DESKTOP_RETRY:
      return { kind: "retry", message: "Reconnecting…" };
    case WS_CLOSE_DESKTOP_WRONG_REPLICA:
      return { kind: "wrong-replica", message: "Reconnecting…" };
    case WS_CLOSE_DESKTOP_HOST_OFFLINE:
      return { kind: "host-offline", message: "The host is offline." };
    case WS_CLOSE_DESKTOP_UNSUPPORTED:
      return { kind: "unsupported", message: "This host has no desktop to show." };
    case WS_CLOSE_DESKTOP_VNC_UNREACHABLE:
      return { kind: "vnc-unreachable", message: reason || "VNC server not reachable" };
    case WS_CLOSE_DESKTOP_BUSY:
      return { kind: "disconnected", message: "Too many people are viewing this desktop." };
    case WS_CLOSE_DESKTOP_FELL_BEHIND:
      return { kind: "disconnected", message: "The connection fell behind." };
    default:
      return { kind: "disconnected", message: "Disconnected from the desktop." };
  }
}
