/** Calls to read and turn a host's own Chrome on or off; `chrome_browser_setup.py` is their other end. */

import { callHostChromeBrowserRoute } from "./hostChromeBrowserRoute";

export interface HostChromeResult {
  /** `ok`, or why not: `busy`, `unavailable`, `failed`, `not_supported`, `server_not_supported`, `offline`, `forbidden`, `error`… */
  status: string;
  /** Whether the host runs its own Chrome for the Chrome browser tab now. */
  enabled: boolean;
  /** Whether the host's config.yaml turns it on at start. */
  saved: boolean;
  /** The host was started with `--chrome-browser`, which turns it on at every start. */
  requestedByFlag: boolean;
  /** The host points sessions at a Chrome of the user's own, so it runs none. */
  external: boolean;
  /** Whether the host answered with its state, so the fields above are real. */
  answered: boolean;
  error?: string;
}

const NOT_OWNER = "Only this host's owner can turn its Chrome browser on or off.";
/** Statuses the host answers with its state; the rest come before the host is asked. */
const HOST_ANSWERS = new Set(["ok", "busy", "unavailable", "failed"]);

async function call(hostId: string, init: RequestInit): Promise<HostChromeResult> {
  const { status, fields, error } = await callHostChromeBrowserRoute(
    hostId,
    "host_chrome",
    init,
    NOT_OWNER,
  );
  return {
    status,
    enabled: fields.enabled === true,
    saved: fields.saved === true,
    requestedByFlag: fields.requested_by_flag === true,
    external: fields.external === true,
    answered: HOST_ANSWERS.has(status),
    ...(error !== undefined ? { error } : {}),
  };
}

/** Whether the host runs its own Chrome, and what decides it. */
export function getHostChrome(hostId: string): Promise<HostChromeResult> {
  return call(hostId, { method: "GET" });
}

/** Start or stop the host's own Chrome now; the host saves it for its next start too. */
export function saveHostChrome(hostId: string, enabled: boolean): Promise<HostChromeResult> {
  return call(hostId, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  });
}
