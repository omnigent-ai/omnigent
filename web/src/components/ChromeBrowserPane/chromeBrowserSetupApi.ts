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
  /** The host can copy cookies from the owner's everyday Chrome. */
  copySignInsAvailable?: boolean;
  /** It can copy every site at once, not just chosen ones. */
  copyAllSignInsAvailable?: boolean;
}

/** What the session's host offers in the Chrome browser menu. */
export interface ChromeBrowserMenuOptions {
  signIn: boolean;
  copySignIns: boolean;
  /** Import can take every site; without it, only chosen sites (an older host or shell). */
  copyAllSites: boolean;
}

/** The `status` the copy route answers, or `error` when the call itself failed. */
export type CopySignInsStatus =
  | "ok"
  | "refused"
  | "busy"
  | "invalid"
  | "unavailable"
  | "failed"
  | "not_supported"
  | "offline"
  | "error";

export interface CopySignInsResult {
  status: CopySignInsStatus;
  error?: string;
  /** For `refused`: `unsupported_platform`, `no_source`, `keychain_denied`, `keychain_timeout`… */
  reason?: string;
  /** Cookies the host's Chrome holds after the copy. */
  copied: number;
  /** The sites copied; for a preview, the sites the host's setting lists. */
  domains: string[];
  /** Listed sites with a cookie the host's Chrome now holds. */
  domainsCopied: string[];
  /** Listed sites the everyday Chrome had no cookies for. */
  domainsWithoutCookies: string[];
  /** Listed sites with a cookie the host's Chrome didn't keep. */
  domainsRejected: string[];
  /** Cookies that couldn't be decrypted, so weren't copied. */
  skipped: number;
  /** The everyday Chrome profile's name. */
  sourceProfile?: string;
  /** For every site: how many it had, and how many have a sign-in now; the lists name a few. */
  sitesTotal?: number;
  sitesCopiedTotal?: number;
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

/** Call a setup route; its JSON fields and HTTP status, or null when it couldn't be reached. */
async function fetchSetupRoute(
  sessionId: string,
  action: string,
  method: "GET" | "POST",
  payload?: Record<string, unknown>,
): Promise<{ fields: Record<string, unknown>; httpStatus: number } | null> {
  let response: Response;
  try {
    // A 429 here is the host's starts-per-10-minutes limit, which the user is told; a
    // minute of retries can't outlast it.
    response = await authenticatedFetch(
      setupPath(sessionId, action),
      payload === undefined
        ? { method, retryRateLimited: false }
        : {
            method,
            retryRateLimited: false,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          },
    );
  } catch {
    return null;
  }
  // The routes answer JSON with a `status` even when refusing; anything else is a server error.
  const body: unknown = await response.json().catch(() => null);
  const fields = typeof body === "object" && body !== null ? (body as Record<string, unknown>) : {};
  return { fields, httpStatus: response.status };
}

async function callSetupRoute(
  sessionId: string,
  action: string,
  method: "GET" | "POST",
  payload?: Record<string, unknown>,
): Promise<ChromeBrowserSetupResult> {
  const reply = await fetchSetupRoute(sessionId, action, method, payload);
  if (reply === null) return { status: "error", error: UNREACHABLE };
  return setupResultFrom(reply.fields, reply.httpStatus);
}

/** A setup route's JSON, from the server or the desktop's Mac Chrome, as a result. */
export function setupResultFrom(
  fields: Record<string, unknown>,
  httpStatus: number,
): ChromeBrowserSetupResult {
  const result: ChromeBrowserSetupResult = {
    status:
      typeof fields.status === "string" ? (fields.status as ChromeBrowserSetupStatus) : "error",
  };
  // A running setup's `message` is progress, not a refusal, so only `error` is read here.
  if (result.status === "error" || (typeof fields.error === "string" && fields.error)) {
    result.error = errorText(fields, httpStatus);
  }
  if (typeof fields.started_by_session === "string" && fields.started_by_session) {
    result.startedBySession = fields.started_by_session;
  }
  if (typeof fields.setup_completed_at === "string" && fields.setup_completed_at) {
    result.setupCompletedAt = fields.setup_completed_at;
  }
  if (fields.sign_in_available === true) result.signInAvailable = true;
  if (fields.close_when_done === true) result.closeWhenDone = true;
  if (fields.copy_sign_ins_available === true) result.copySignInsAvailable = true;
  if (fields.copy_all_sign_ins_available === true) result.copyAllSignInsAvailable = true;
  return result;
}

function stringList(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === "string")
    : [];
}

async function callCopyRoute(
  sessionId: string,
  method: "GET" | "POST",
  payload?: Record<string, unknown>,
): Promise<CopySignInsResult> {
  const reply = await fetchSetupRoute(sessionId, "copy_sign_ins", method, payload);
  if (reply === null) {
    return {
      status: "error",
      error: UNREACHABLE,
      copied: 0,
      domains: [],
      domainsCopied: [],
      domainsWithoutCookies: [],
      domainsRejected: [],
      skipped: 0,
    };
  }
  return copyResultFrom(reply.fields, reply.httpStatus);
}

/** The copy route's JSON, from the server or the desktop's Mac Chrome, as a result. */
export function copyResultFrom(
  fields: Record<string, unknown>,
  httpStatus: number,
): CopySignInsResult {
  const result: CopySignInsResult = {
    status: typeof fields.status === "string" ? (fields.status as CopySignInsStatus) : "error",
    copied: typeof fields.copied === "number" ? fields.copied : 0,
    domains: stringList(fields.domains),
    domainsCopied: stringList(fields.domains_copied),
    domainsWithoutCookies: stringList(fields.domains_without_cookies),
    domainsRejected: stringList(fields.domains_rejected),
    skipped: typeof fields.skipped === "number" ? fields.skipped : 0,
  };
  if (result.status === "error" || (typeof fields.error === "string" && fields.error)) {
    result.error =
      httpStatus === 504
        ? "The server stopped waiting, but the host may still be finishing the copy. Check the page in a moment."
        : errorText(fields, httpStatus);
  }
  if (typeof fields.reason === "string" && fields.reason) result.reason = fields.reason;
  if (typeof fields.source_profile === "string" && fields.source_profile) {
    result.sourceProfile = fields.source_profile;
  }
  if (typeof fields.sites_total === "number") result.sitesTotal = fields.sites_total;
  if (typeof fields.sites_copied_total === "number") {
    result.sitesCopiedTotal = fields.sites_copied_total;
  }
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

/**
 * Which "Add sign-ins…" choices the host offers: a Chrome window, and copying from Chrome; null
 * when it couldn't be told, as for chromeBrowserSignInAvailable.
 */
export async function chromeBrowserMenuOptions(
  sessionId: string,
): Promise<ChromeBrowserMenuOptions | null> {
  const setup = await callSetupRoute(sessionId, "setup", "GET");
  const answered =
    setup.status === "running" || setup.status === "idle" || setup.status === "failed";
  if (!answered && !NO_SIGN_IN_STATUSES.has(setup.status)) return null;
  return {
    signIn: setup.signInAvailable === true,
    copySignIns: setup.copySignInsAvailable === true,
    copyAllSites: setup.copyAllSignInsAvailable === true,
  };
}

/** What a copy would use: the everyday Chrome profile and the host's sites, or why it can't run. */
export function previewCopySignIns(sessionId: string): Promise<CopySignInsResult> {
  return callCopyRoute(sessionId, "GET");
}

/** The sites an import brings sign-ins over for: chosen ones, or every site in the user's Chrome. */
export type CopySites = readonly string[] | "all";

/** Copy the sign-ins of *sites* from the owner's everyday Chrome into the running browser. */
export function copySignIns(sessionId: string, sites: CopySites): Promise<CopySignInsResult> {
  return callCopyRoute(
    sessionId,
    "POST",
    sites === "all" ? { all_sites: true } : { domains: [...sites] },
  );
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

/** Where the tab's ⋯ menu runs: the session host's Chrome, or the desktop's Mac Chrome. */
export interface ChromeBrowserSetupBackend {
  menuOptions: (sessionId: string) => Promise<ChromeBrowserMenuOptions | null>;
  getSetup: (sessionId: string) => Promise<ChromeBrowserSetupResult>;
  startSetup: (sessionId: string, startUrl?: string) => Promise<ChromeBrowserSetupResult>;
  cancelSetup: (sessionId: string) => Promise<ChromeBrowserSetupResult>;
  reset: (sessionId: string) => Promise<ChromeBrowserSetupResult>;
  previewCopy: (sessionId: string) => Promise<CopySignInsResult>;
  copy: (sessionId: string, sites: CopySites) => Promise<CopySignInsResult>;
}
