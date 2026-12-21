/**
 * Client for per-user harness-login connections
 * (``/v1/connections/{cli}/*``; per-harness CLIs register below as their
 * layers land — the core registers none).
 *
 * A user connects their enterprise harness login once; the server stores
 * it encrypted and vends access tokens to their managed sandboxes. The
 * connect payload is flat fields per CLI (access token, optional refresh
 * token / expiry / plan marker); the server validates it and enforces
 * enterprise allowlists.
 */

import { authenticatedFetch } from "./identity";

export type HarnessLoginCli = "codex" | "claude" | "antigravity";

export const HARNESS_LOGIN_CLIS: HarnessLoginCli[] = ["codex", "claude", "antigravity"];

/** Shape of ``GET /v1/connections/{cli}/status``. */
export interface HarnessLoginStatus {
  enabled: boolean;
  connected: boolean;
  connected_at: number | null;
  provider: string;
  provider_names: string[];
  restricted: boolean;
  status: string | null;
  /** Status machine state; absent on older servers. */
  connection_status?: "connected" | "expiring" | "needs_relogin" | "revoked" | null;
  status_reason?: string | null;
  /** Unix epoch seconds the access token expires, or null. */
  expires_at: number | null;
  tenant: Record<string, string>;
  /** Whether the server login broker can run this harness's sign-in flow. */
  broker_available: boolean;
  /** "paste_code" (paste authorization code back) or "device" (enter code at vendor). */
  broker_flow: "paste_code" | "device" | null;
}

/** One in-flight login-broker attempt. Never carries credential material. */
export interface HarnessLoginAttempt {
  attempt_id: string;
  cli: string;
  flow: "paste_code" | "device";
  state:
    | "starting"
    | "awaiting_code"
    | "awaiting_device"
    | "completing"
    | "completed"
    | "failed"
    | "cancelled";
  verification_url: string | null;
  user_code: string | null;
  expires_at: number;
  error: string | null;
  connected?: boolean;
}

/** Error carrying the server's detail message (e.g. allowlist rejection). */
export class HarnessLoginError extends Error {
  status: number;
  constructor(status: number, detail: string) {
    super(detail);
    this.status = status;
  }
}

async function detailOf(res: Response): Promise<string> {
  try {
    const body = (await res.json()) as { detail?: unknown };
    if (typeof body.detail === "string" && body.detail) return body.detail;
  } catch {
    // fall through to the status-based message
  }
  return `Request failed: ${res.status}`;
}

/**
 * Fetch one harness login's status, or null when the server has no such
 * provider configured (404) — the card is then not offered.
 */
export async function fetchHarnessLoginStatus(
  cli: HarnessLoginCli,
): Promise<HarnessLoginStatus | null> {
  const res = await authenticatedFetch(`/v1/connections/${cli}/status`);
  if (res.status === 404) return null;
  if (!res.ok) throw new HarnessLoginError(res.status, await detailOf(res));
  return (await res.json()) as HarnessLoginStatus;
}

/** Connect/import a harness login. Throws HarnessLoginError on rejection. */
export async function connectHarnessLogin(
  cli: HarnessLoginCli,
  credential: Record<string, unknown>,
): Promise<void> {
  const res = await authenticatedFetch(`/v1/connections/${cli}/connect`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ credential }),
  });
  if (!res.ok) throw new HarnessLoginError(res.status, await detailOf(res));
}

/** Disconnect a harness login; vending stops immediately. */
export async function disconnectHarnessLogin(cli: HarnessLoginCli): Promise<void> {
  const res = await authenticatedFetch(`/v1/connections/${cli}/disconnect`, {
    method: "POST",
  });
  if (!res.ok) throw new HarnessLoginError(res.status, await detailOf(res));
}

async function attemptOf(res: Response): Promise<HarnessLoginAttempt> {
  if (!res.ok) throw new HarnessLoginError(res.status, await detailOf(res));
  return (await res.json()) as HarnessLoginAttempt;
}

/** Start a login-broker attempt; returns the sign-in URL / device code. */
export async function startHarnessLogin(cli: HarnessLoginCli): Promise<HarnessLoginAttempt> {
  const res = await authenticatedFetch(`/v1/connections/${cli}/login/start`, {
    method: "POST",
  });
  return attemptOf(res);
}

/** Submit the authorization code from the vendor sign-in page (once). */
export async function submitHarnessLoginCode(
  cli: HarnessLoginCli,
  attemptId: string,
  code: string,
): Promise<HarnessLoginAttempt> {
  const res = await authenticatedFetch(`/v1/connections/${cli}/login/${attemptId}/code`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code }),
  });
  return attemptOf(res);
}

/** Poll a login attempt; on completion the server has stored the login. */
export async function pollHarnessLogin(
  cli: HarnessLoginCli,
  attemptId: string,
): Promise<HarnessLoginAttempt> {
  const res = await authenticatedFetch(`/v1/connections/${cli}/login/${attemptId}`);
  return attemptOf(res);
}

/** Cancel an in-flight login attempt. */
export async function cancelHarnessLogin(cli: HarnessLoginCli, attemptId: string): Promise<void> {
  const res = await authenticatedFetch(`/v1/connections/${cli}/login/${attemptId}/cancel`, {
    method: "POST",
  });
  if (!res.ok) throw new HarnessLoginError(res.status, await detailOf(res));
}
