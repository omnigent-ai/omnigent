/** Calls to the server's Chrome browser setup routes; `chrome_browser_setup.py` is their other end. */

import { authenticatedFetch } from "@/lib/identity";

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
}

const UNREACHABLE = "Couldn't reach the server. Try again.";

function setupPath(sessionId: string, action: string): string {
  return `/v1/sessions/${encodeURIComponent(sessionId)}/resources/chrome_browser/${action}`;
}

async function callSetupRoute(
  sessionId: string,
  action: string,
  method: "GET" | "POST",
): Promise<ChromeBrowserSetupResult> {
  let response: Response;
  try {
    response = await authenticatedFetch(setupPath(sessionId, action), { method });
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
  if (typeof fields.error === "string" && fields.error) result.error = fields.error;
  else if (typeof fields.detail === "string" && fields.detail) result.error = fields.detail;
  else if (result.status === "error") result.error = `The server answered ${response.status}.`;
  if (typeof fields.started_by_session === "string" && fields.started_by_session) {
    result.startedBySession = fields.started_by_session;
  }
  if (typeof fields.setup_completed_at === "string" && fields.setup_completed_at) {
    result.setupCompletedAt = fields.setup_completed_at;
  }
  return result;
}

/** Open the sign-in window on the session's host, or join a setup already running. */
export function startChromeBrowserSetup(sessionId: string): Promise<ChromeBrowserSetupResult> {
  return callSetupRoute(sessionId, "setup", "POST");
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
