/**
 * The Chrome browser tab's ⋯ menu for the desktop's Mac Chrome: the sign-in
 * window, Copy from my Chrome and Reset run in Electron main
 * (`web/electron/src/macChromeSignIns.js`), and the sites to copy come from the
 * server's deployment setting, which no session or host owns.
 */

import { authenticatedFetch } from "@/lib/identity";
import {
  type ChromeBrowserSetupBackend,
  copyResultFrom,
  setupResultFrom,
  UNREACHABLE,
} from "./chromeBrowserSetupApi";
import {
  type MacChromeRouteReply,
  type MacChromeViewerBridge,
  macChromeUser,
} from "./macChromeLocalSocket";

/** The parts of the server's Chrome profile setup setting the Mac uses. */
export interface DeploymentSignInSetting {
  /** Sites "Copy from my Chrome" lists, before the user adds or removes any. */
  copySignInDomains: string[];
  /** Where the sign-in window opens when no page is chosen. */
  setupStartUrl: string | null;
}

const NO_SETTING: DeploymentSignInSetting = { copySignInDomains: [], setupStartUrl: null };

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
  const { copy_sign_in_domains: domains, setup_start_url: startUrl } = deployment as Record<
    string,
    unknown
  >;
  return {
    copySignInDomains: Array.isArray(domains)
      ? domains.filter((domain): domain is string => typeof domain === "string")
      : [],
    setupStartUrl: typeof startUrl === "string" && startUrl ? startUrl : null,
  };
}

async function asked(call: () => Promise<MacChromeRouteReply>): Promise<MacChromeRouteReply> {
  try {
    const reply = await call();
    return typeof reply === "object" && reply !== null ? reply : { status: "error" };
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
