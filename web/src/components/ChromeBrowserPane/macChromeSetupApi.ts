/**
 * The Chrome browser tab's ⋯ menu for the desktop's Mac Chrome: the sign-in
 * window, Copy from my Chrome and Reset run in Electron main
 * (`web/electron/src/macChromeSignIns.js`). The deployment's setting, which no
 * session or host owns, gives the sites to copy, the sign-in start page and the
 * pages that mean the profile needs a sign-in.
 */

import { authenticatedFetch } from "@/lib/identity";
import {
  type MacChromeRouteReply,
  type MacChromeViewerBridge,
  macChromeUser,
} from "@/lib/macChrome";
import {
  type ChromeBrowserSetupBackend,
  copyResultFrom,
  setupResultFrom,
  UNREACHABLE,
} from "./chromeBrowserSetupApi";

/** Patterns a page's address is matched against, as the host's `_matches_any`. */
interface PagePatterns {
  patterns: string[];
  /** `regex`: each matches the whole address; `prefix`: plain address prefixes. */
  match: "regex" | "prefix";
}

/** The parts of the server's Chrome profile setup setting the Mac uses. */
export interface DeploymentSignInSetting {
  /** Sites "Copy from my Chrome" lists, before the user adds or removes any. */
  copySignInDomains: string[];
  /** Where the sign-in window opens when no page is chosen; without it, no page needs a sign-in. */
  setupStartUrl: string | null;
  /** Pages meaning the profile needs a sign-in. */
  needsSetup: PagePatterns;
  /** Pages meaning it needs one only until a sign-in has finished once. */
  firstSetup: PagePatterns;
}

const NO_PATTERNS: PagePatterns = { patterns: [], match: "regex" };
const NO_SETTING: DeploymentSignInSetting = {
  copySignInDomains: [],
  setupStartUrl: null,
  needsSetup: NO_PATTERNS,
  firstSetup: NO_PATTERNS,
};

const strings = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];

function pagePatterns(patterns: unknown, match: unknown): PagePatterns {
  return { patterns: strings(patterns), match: match === "prefix" ? "prefix" : "regex" };
}

/**
 * The deployment's sign-in setting. A server without the route, with the Chrome
 * browser off, or without a setting lists no sites; the user can still add some.
 */
export async function deploymentSignInSetting(): Promise<DeploymentSignInSetting> {
  let body: unknown;
  try {
    const response = await authenticatedFetch("/v1/chrome_browser/profile_setup");
    if (!response.ok) return NO_SETTING;
    body = await response.json();
  } catch {
    return NO_SETTING;
  }
  const deployment =
    typeof body === "object" && body !== null
      ? (body as { deployment?: unknown }).deployment
      : null;
  if (typeof deployment !== "object" || deployment === null) return NO_SETTING;
  const fields = deployment as Record<string, unknown>;
  const startUrl = fields.setup_start_url;
  return {
    copySignInDomains: strings(fields.copy_sign_in_domains),
    setupStartUrl: typeof startUrl === "string" && startUrl ? startUrl : null,
    needsSetup: pagePatterns(fields.needs_setup_patterns, fields.needs_setup_match),
    firstSetup: pagePatterns(fields.first_setup_patterns, fields.first_setup_match),
  };
}

const BARE_ORIGIN = /^[a-z][a-z0-9+.-]*:\/\/[^/?#]+$/i;

/** The host's `address_prefix_matches`: a bare origin must end at the host. */
function prefixMatches(prefix: string, url: string): boolean {
  const trimmed = prefix.trim();
  if (!trimmed || !url.startsWith(trimmed)) return false;
  const rest = url.slice(trimmed.length);
  return rest === "" || !BARE_ORIGIN.test(trimmed) || "/?#".includes(rest[0]);
}

function matchesAny({ patterns, match }: PagePatterns, url: string): boolean {
  return patterns.some((pattern) => {
    if (match === "prefix") return prefixMatches(pattern, url);
    try {
      // Python's fullmatch; a pattern JS can't read never matches, as the server checked it.
      return new RegExp(`^(?:${pattern})$`).test(url);
    } catch {
      return false;
    }
  });
}

/**
 * Whether a page at `url` means the Mac's Chrome needs a sign-in, as the host's `needs_setup`;
 * `setupCompleted`: a sign-in window has finished on this profile since the app started.
 */
export function macChromeNeedsSetup(
  setting: DeploymentSignInSetting,
  url: string,
  setupCompleted: boolean,
): boolean {
  if (setting.setupStartUrl === null || !url) return false;
  return (
    matchesAny(setting.needsSetup, url) || (!setupCompleted && matchesAny(setting.firstSetup, url))
  );
}

async function asked(call: () => Promise<MacChromeRouteReply>): Promise<MacChromeRouteReply> {
  try {
    const reply = await call();
    return typeof reply === "object" && reply !== null
      ? reply
      : { status: "error", error: "The desktop app didn't answer. Try again." };
  } catch {
    return { status: "error", error: UNREACHABLE };
  }
}

/** The ⋯ menu on this desktop's Mac Chrome; `setting` is read once per call that needs it. */
export function macChromeSetupBackend(
  bridge: MacChromeViewerBridge,
  setting: () => Promise<DeploymentSignInSetting> = deploymentSignInSetting,
): ChromeBrowserSetupBackend {
  const setup = async (call: () => Promise<MacChromeRouteReply>) =>
    setupResultFrom(await asked(call), 200);
  const copyReply = async (call: () => Promise<MacChromeRouteReply>) =>
    copyResultFrom(await asked(call), 200);
  return {
    // The Mac always has both: a window on its own screen, and the user's own Chrome to copy from.
    menuOptions: () => Promise.resolve({ signIn: true, copySignIns: true }),
    getSetup: () => setup(() => bridge.signInStatus(macChromeUser())),
    startSetup: async (_sessionId, startUrl) => {
      const start = startUrl ?? (await setting()).setupStartUrl ?? undefined;
      return setup(() => bridge.signIn(start, macChromeUser()));
    },
    cancelSetup: () => setup(() => bridge.cancelSignIn(macChromeUser())),
    reset: () => setup(() => bridge.resetBrowser(macChromeUser())),
    previewCopy: async () => {
      const { copySignInDomains } = await setting();
      return copyReply(() => bridge.previewCopySignIns(copySignInDomains, macChromeUser()));
    },
    copy: (_sessionId, domains) => copyReply(() => bridge.copySignIns(domains, macChromeUser())),
  };
}
