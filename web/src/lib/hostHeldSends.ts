/**
 * How long a held send waits while the host already reads online. The health
 * poll can miss a short outage, so the send retries after this even without
 * having seen the host offline; if the host is still down the server refuses
 * it again and it goes back to waiting.
 */
export const HOST_HOLD_RECHECK_MS = 60_000;

/**
 * Decides what to do with sends held for an offline host: "release" once the host
 * has gone offline and come back; "recheck" (release after HOST_HOLD_RECHECK_MS) if
 * it reads online but was never seen offline; "hold" while it reads offline or unknown.
 */
export function hostHoldRelease(
  hostOnline: boolean | null | undefined,
  seenOffline: boolean,
): "release" | "recheck" | "hold" {
  if (hostOnline !== true) return "hold";
  return seenOffline ? "release" : "recheck";
}
