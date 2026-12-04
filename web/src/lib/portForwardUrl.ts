import { resolveWebSocketUrl } from "./host";

/** Dev-server ports worth offering as one-tap chips; any port may be typed in. */
export const COMMON_DEV_PORTS = [3000, 5173, 8000, 8080, 4200, 5000, 9000, 8888];

/**
 * Path-and-query portion of the port-forward relay URL, mirroring
 * `buildAttachPath` for terminal attach: `omnigent_slice_key` pins the
 * WebSocket to the replica holding the session runner's tunnel.
 */
export function buildPortForwardPath(
  sessionId: string,
  remotePort: number,
  hostId?: string,
): string {
  const path =
    `/v1/sessions/${encodeURIComponent(sessionId)}` +
    `/resources/ports/${encodeURIComponent(remotePort)}/connect`;
  return hostId ? `${path}?omnigent_slice_key=${encodeURIComponent(hostId)}` : path;
}

/** Fully-qualified `ws(s)://` URL for the port-forward relay endpoint. */
export function buildPortForwardUrl(
  sessionId: string,
  remotePort: number,
  hostId?: string,
): string {
  return resolveWebSocketUrl(buildPortForwardPath(sessionId, remotePort, hostId));
}

/** Parse a user-typed port: a valid port number, or a message to show. */
export function parsePortForwardInput(value: string): { port: number } | { error: string } {
  const trimmed = value.trim();
  if (!/^\d+$/.test(trimmed)) return { error: "Enter a port number." };
  const port = Number(trimmed);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    return { error: "Enter a port between 1 and 65535." };
  }
  return { port };
}

/**
 * User-facing message for a relay WebSocket close. Kept in sync with
 * `portForwardCloseMessage` in `web/electron/src/portForwards.js`, which
 * is the copy the main process uses for probe/pump closes.
 */
export function portForwardCloseMessage(code?: number | null, reason?: string | null): string {
  switch (code) {
    case 4406:
      return "That port can't be forwarded from this sandbox.";
    case 4407:
      return "Nothing is listening on that port in this sandbox yet. Start the dev server, then try again.";
    case 4403:
      return "The server refused this forward. Update the desktop app and try again.";
    case 1008:
      return "You're not allowed to forward a port on this session. Check that you're signed in and own it, or have edit access.";
    case 1013:
      return "The session's runner isn't reachable right now. Try again in a moment.";
    case 4500:
      return "The server can't relay ports right now. Try again in a moment.";
    default:
      return reason ? `The forward closed: ${reason}` : "The forward closed unexpectedly.";
  }
}
