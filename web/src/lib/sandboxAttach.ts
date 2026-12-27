import { ApiError } from "./sessionsApi";

// Mirrors MOVE_CLAIM_RUNNER_ID_PREFIX on the server: a runner id no runner holds, set
// while a sandbox launch owns the session.
const MOVE_CLAIM_RUNNER_ID_PREFIX = "runner_token_move_";

/** Whether `runnerId` is the claim of a sandbox launch still starting for the session. */
export function isSandboxMoveClaim(runnerId: string | null | undefined): boolean {
  return runnerId != null && runnerId.startsWith(MOVE_CLAIM_RUNNER_ID_PREFIX);
}

/**
 * Whether `error` is an older server's refusal to attach a sandbox to a session with no
 * host, which it only knows how to move off a host.
 */
export function isLegacyAttachRefusal(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    error.status === 409 &&
    error.message.includes("no host to move from")
  );
}

export const LEGACY_ATTACH_MESSAGE =
  "This server can't start a sandbox for a session with no host yet; it needs an upgrade. Reconnect one of your machines instead.";

/** Whether the server says `provider` takes a session moved off another host. */
export function providerAcceptsSessionMove(
  info: {
    sandbox_provider: string | null;
    sandbox_provider_capabilities?: Record<string, { accepts_session_move?: boolean }>;
  },
  provider: string | null,
): boolean {
  return (
    info.sandbox_provider_capabilities?.[provider ?? info.sandbox_provider ?? ""]
      ?.accepts_session_move === true
  );
}
