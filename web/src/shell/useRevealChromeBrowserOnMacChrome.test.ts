// Guards that an agent's navigate run in this Mac's Chrome brings the session's Chrome browser
// tab forward, and that nothing else does. The workspace's tab handler is a real registration
// with the link router; only the server's feature list is a fake.

import { renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import type * as CapabilitiesModule from "@/lib/capabilities";
import { emitBrowserActionRequest } from "@/lib/browserActionBus";
import { registerChromeBrowserLinkHandler } from "@/lib/chromeBrowserLinks";
import { notifyMacChromeAction } from "@/lib/macChrome";
import { useRevealChromeBrowserOnMacChrome } from "./useRevealChromeBrowserOnMacChrome";

const SERVER_INFO: ServerInfo = {
  ...FALLBACK_SERVER_INFO,
  features: { ...FALLBACK_SERVER_INFO.features, chrome_browser: true },
};
vi.mock("@/lib/capabilities", async (importOriginal) => ({
  ...(await importOriginal<typeof CapabilitiesModule>()),
  getCachedServerInfo: () => SERVER_INFO,
}));

/** The tab each session's workspace showed, as its Chrome browser tab handler hears it. */
let shown: string[] = [];
let unregister: (() => void)[] = [];
beforeEach(() => {
  shown = [];
  unregister = ["conv_1", "conv_2"].map((session) =>
    registerChromeBrowserLinkHandler(session, (url) => {
      if (url === null) shown.push(session);
      return true;
    }),
  );
});
afterEach(() => {
  for (const stop of unregister) stop();
});

describe("useRevealChromeBrowserOnMacChrome", () => {
  it("shows the Chrome browser tab for a navigate the Mac's Chrome runs", () => {
    const { unmount } = renderHook(() => useRevealChromeBrowserOnMacChrome("conv_1"));
    notifyMacChromeAction("conv_1", "navigate");
    expect(shown).toEqual(["conv_1"]);
    unmount();
    notifyMacChromeAction("conv_1", "navigate");
    expect(shown).toEqual(["conv_1"]);
  });

  it("leaves other actions, other sessions and mere requests alone", () => {
    renderHook(() => useRevealChromeBrowserOnMacChrome("conv_1"));
    notifyMacChromeAction("conv_1", "click");
    notifyMacChromeAction("conv_2", "navigate");
    // Eligible for this Mac, but not run there yet: the user may still say no.
    emitBrowserActionRequest(
      {
        type: "browser_action_request",
        actionId: "baction_1",
        action: "navigate",
        args: { url: "https://example.com/" },
        macChromeEligible: true,
        boundDevice: "mac-this",
      },
      "conv_1",
    );
    expect(shown).toEqual([]);
  });
});
