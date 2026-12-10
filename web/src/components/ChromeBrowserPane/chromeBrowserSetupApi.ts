/** Calls to the server's Chrome browser setup routes; `chrome_browser_setup.py` is their other end. */

import { authenticatedFetch, WRONG_REPLICA_CODE } from "@/lib/identity";

/** The `status` a setup route answers, or `error` when the call itself failed. */
export type ChromeBrowserSetupStatus =
  | "started"
  | "already_running"
  | "rate_limited"
  | "unavailable"
  | "not_supported"
  | "offline"
  | "ok"
  | "busy"
  | "not_found"
  | "running"
  | "idle"
  | "failed"
  | "error";

export interface ChromeBrowserSetupResult {
  status: ChromeBrowserSetupStatus;
  /** Text to show the user when the call did not do what was asked. */
  error?: string;
  startedBySession?: string;
  /** When the host's profile last finished setup; a newer value means a setup succeeded. */
  setupCompletedAt?: string;
  /** The host can open a sign-in window at a chosen start page. */
  signInAvailable?: boolean;
  /** The started setup ends when its window closes signed in. */
  closeWhenDone?: boolean;
}

export const UNREACHABLE = "Couldn't reach the server. Try again.";
const OWNER_ONLY = "Only the session owner can set up or reset this browser.";
const WRONG_REPLICA =
  "This session's host is connected to another server replica right now. Try again in a moment.";

/** Text for a failed call: the route's own reason, or one for the server's error object. */
export function errorText(fields: Record<string, unknown>, httpStatus: number): string {
  if (typeof fields.error === "string" && fields.error) return fields.error;
  const nested =
    typeof fields.error === "object" && fields.error !== null
      ? (fields.error as Record<string, unknown>)
      : {};
  // The fetch layer already re-addressed it; a second miss means the host just moved.
  if (nested.code === WRONG_REPLICA_CODE) return WRONG_REPLICA;
  if (httpStatus === 403) return OWNER_ONLY;
  if (typeof nested.message === "string" && nested.message) return nested.message;
  if (typeof fields.detail === "string" && fields.detail) return fields.detail;
  return `The server answered ${httpStatus}.`;
}

function setupPath(sessionId: string, action: string): string {
  return `/v1/sessions/${encodeURIComponent(sessionId)}/resources/chrome_browser/${action}`;
}

async function callSetupRoute(
  sessionId: string,
  action: string,
  method: "GET" | "POST",
  payload?: Record<string, unknown>,
): Promise<ChromeBrowserSetupResult> {
  let response: Response;
  try {
    response = await authenticatedFetch(
      setupPath(sessionId, action),
      payload === undefined
        ? { method }
        : {
            method,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          },
    );
  } catch {
    return { status: "error", error: UNREACHABLE };
  }
  // The routes answer JSON with a `status` even when refusing; anything else is a server error.
  const body: unknown = await response.json().catch(() => null);
  const fields = typeof body === "object" && body !== null ? (body as Record<string, unknown>) : {};
  const result: ChromeBrowserSetupResult = {
    status:
      typeof fields.status === "string" ? (fields.status as ChromeBrowserSetupStatus) : "error",
  };
  // A running setup's `message` is progress, not a refusal, so only `error` is read here.
  if (result.status === "error" || (typeof fields.error === "string" && fields.error)) {
    result.error = errorText(fields, response.status);
  }
  if (typeof fields.started_by_session === "string" && fields.started_by_session) {
    result.startedBySession = fields.started_by_session;
  }
  if (typeof fields.setup_completed_at === "string" && fields.setup_completed_at) {
    result.setupCompletedAt = fields.setup_completed_at;
  }
  if (fields.sign_in_available === true) result.signInAvailable = true;
  if (fields.close_when_done === true) result.closeWhenDone = true;
  return result;
}

/**
 * Open the sign-in window on the session's host, or join a setup already running.
 *
 * @param startUrl The page the window opens at; without it, the host's profile setup setting's.
 */
export function startChromeBrowserSetup(
  sessionId: string,
  startUrl?: string,
): Promise<ChromeBrowserSetupResult> {
  return callSetupRoute(
    sessionId,
    "setup",
    "POST",
    startUrl === undefined ? undefined : { start_url: startUrl },
  );
}

/** Statuses that say the host can't open a sign-in window, as opposed to not answering. */
const NO_SIGN_IN_STATUSES: ReadonlySet<ChromeBrowserSetupStatus> = new Set([
  "not_supported",
  "unavailable",
]);

/**
 * Whether the session's host can open a sign-in window at a chosen start page, or null when
 * it couldn't be told, such as while the host is offline or the call failed.
 */
export async function chromeBrowserSignInAvailable(sessionId: string): Promise<boolean | null> {
  const result = await callSetupRoute(sessionId, "setup", "GET");
  if (result.signInAvailable === true) return true;
  if (result.status === "running" || result.status === "idle" || result.status === "failed") {
    return false;
  }
  return NO_SIGN_IN_STATUSES.has(result.status) ? false : null;
}

/** The host's setup state: `running`, `idle` or `failed`, read from the host. */
export function getChromeBrowserSetup(sessionId: string): Promise<ChromeBrowserSetupResult> {
  return callSetupRoute(sessionId, "setup", "GET");
}

/** Close the sign-in window and bring the host's Chrome back as it was. */
export function cancelChromeBrowserSetup(sessionId: string): Promise<ChromeBrowserSetupResult> {
  return callSetupRoute(sessionId, "setup/cancel", "POST");
}

/** Sign the host's Chrome out by deleting its profile. */
export function resetChromeBrowser(sessionId: string): Promise<ChromeBrowserSetupResult> {
  return callSetupRoute(sessionId, "reset", "POST");
}
