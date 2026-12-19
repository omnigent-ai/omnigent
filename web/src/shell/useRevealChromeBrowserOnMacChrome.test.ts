import { renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { emitBrowserActionRequest } from "@/lib/browserActionBus";
import { revealChromeBrowser } from "@/lib/chromeBrowserLinks";
import { notifyMacChromeAction } from "@/lib/macChrome";
import { useRevealChromeBrowserOnMacChrome } from "./useRevealChromeBrowserOnMacChrome";

vi.mock("@/lib/chromeBrowserLinks", () => ({ revealChromeBrowser: vi.fn(() => true) }));

beforeEach(() => vi.mocked(revealChromeBrowser).mockClear());

describe("useRevealChromeBrowserOnMacChrome", () => {
  it("shows the Chrome browser tab for a navigate the Mac's Chrome runs", () => {
    const { unmount } = renderHook(() => useRevealChromeBrowserOnMacChrome("conv_1"));
    notifyMacChromeAction("conv_1", "navigate");
    expect(revealChromeBrowser).toHaveBeenCalledWith("conv_1");
    unmount();
    notifyMacChromeAction("conv_1", "navigate");
    expect(revealChromeBrowser).toHaveBeenCalledOnce();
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
    expect(revealChromeBrowser).not.toHaveBeenCalled();
  });
});
