/** Calls to read and save a host's own Chrome browser profile setup; `chrome_browser_setup.py` is their other end. */

import { callHostChromeBrowserRoute } from "./hostChromeBrowserRoute";

/** How a pattern field matches: a full-match regex, or a plain address prefix. */
export type PatternSyntax = "regex" | "prefix";

/** The host's profile setup setting, as the runner's `ChromeBrowserProfileSetup` holds it. */
export interface ChromeBrowserProfileSetupValue {
  /** Absent when the setting only lists `copy_sign_in_domains`. */
  setup_start_url?: string;
  setup_done_pattern?: string | null;
  setup_done_match?: PatternSyntax;
  needs_setup_patterns?: string[];
  needs_setup_match?: PatternSyntax;
  first_setup_patterns?: string[];
  first_setup_match?: PatternSyntax;
  /** Sites "Add sign-ins…" > "Copy from my Chrome" starts with. */
  copy_sign_in_domains?: string[];
  /** Fields this page doesn't edit, such as `first_setup_patterns`, are kept as they were. */
  [key: string]: unknown;
}

export interface HostProfileSetupResult {
  /** `ok`, or why not: `not_supported`, `offline`, `invalid`, `set_by_deployment`, `forbidden`, `error`… */
  status: string;
  /** The server's setting, which every host uses when set; read-only here. */
  deployment: ChromeBrowserProfileSetupValue | null;
  /** The host's own saved setting. */
  saved: ChromeBrowserProfileSetupValue | null;
  /** The host's environment variable's setting, which applies while nothing is saved. */
  environment: ChromeBrowserProfileSetupValue | null;
  error?: string;
}

const NOT_OWNER = "Only this host's owner can change its profile setup.";

function settingOrNull(value: unknown): ChromeBrowserProfileSetupValue | null {
  return typeof value === "object" && value !== null
    ? (value as ChromeBrowserProfileSetupValue)
    : null;
}

async function call(hostId: string, init: RequestInit): Promise<HostProfileSetupResult> {
  const { status, fields, error } = await callHostChromeBrowserRoute(
    hostId,
    "profile_setup",
    init,
    NOT_OWNER,
  );
  return {
    status,
    deployment: settingOrNull(fields.deployment),
    saved: settingOrNull(fields.saved),
    environment: settingOrNull(fields.environment),
    ...(error !== undefined ? { error } : {}),
  };
}

/** The host's saved profile setup, and the deployment's, which wins when set. */
export function getHostProfileSetup(hostId: string): Promise<HostProfileSetupResult> {
  return call(hostId, { method: "GET" });
}

/** Save the host's profile setup, or remove it with `null`. */
export function saveHostProfileSetup(
  hostId: string,
  setting: ChromeBrowserProfileSetupValue | null,
): Promise<HostProfileSetupResult> {
  return call(hostId, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ profile_setup: setting }),
  });
}
