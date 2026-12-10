/** Calls to read and save a host's own Chrome browser profile setup; `chrome_browser_setup.py` is their other end. */

import { errorText, UNREACHABLE } from "@/components/ChromeBrowserPane/chromeBrowserSetupApi";
import { authenticatedFetch } from "@/lib/identity";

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

function profileSetupPath(hostId: string): string {
  return `/v1/hosts/${encodeURIComponent(hostId)}/chrome_browser/profile_setup`;
}

function settingOrNull(value: unknown): ChromeBrowserProfileSetupValue | null {
  return typeof value === "object" && value !== null
    ? (value as ChromeBrowserProfileSetupValue)
    : null;
}

async function call(hostId: string, init: RequestInit): Promise<HostProfileSetupResult> {
  let response: Response;
  try {
    response = await authenticatedFetch(profileSetupPath(hostId), init);
  } catch {
    return {
      status: "error",
      deployment: null,
      saved: null,
      environment: null,
      error: UNREACHABLE,
    };
  }
  const body: unknown = await response.json().catch(() => null);
  const fields = typeof body === "object" && body !== null ? (body as Record<string, unknown>) : {};
  const result: HostProfileSetupResult = {
    status: typeof fields.status === "string" ? fields.status : "error",
    deployment: settingOrNull(fields.deployment),
    saved: settingOrNull(fields.saved),
    environment: settingOrNull(fields.environment),
  };
  if (response.status === 403) {
    // The host's owner, not the session's: errorText's own 403 text names sessions.
    result.status = "forbidden";
    result.error = NOT_OWNER;
  } else if (result.status !== "ok") {
    result.error = errorText(fields, response.status);
  }
  return result;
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
