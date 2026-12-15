import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import type * as CapabilitiesModule from "@/lib/capabilities";
import {
  effectiveDefaultBrowser,
  onChromeBrowserLinkQueued,
  queueChromeBrowserLink,
  registerChromeBrowserLinkHandler,
  revealChromeBrowser,
  takeChromeBrowserLink,
} from "@/lib/chromeBrowserLinks";
import {
  readDefaultBrowser,
  readOpenLinksInApp,
  writeDefaultBrowser,
  writeOpenLinksInApp,
} from "@/lib/linkOpenPreferences";
import {
  followLinkWithPopupFallback,
  maybeOpenLinkInApp,
  openLinkOutsideChromeBrowser,
} from "@/lib/openLinkInApp";

let serverInfo: ServerInfo | null = null;
vi.mock("@/lib/capabilities", async (importOriginal) => ({
  ...(await importOriginal<typeof CapabilitiesModule>()),
  getCachedServerInfo: () => serverInfo,
}));
vi.mock("@/components/ui/toast", () => ({ showToast: vi.fn() }));
vi.mock("@/lib/fetchSessionHostId", () => ({ fetchSessionHostId: vi.fn(async () => null) }));

const CONV = "conv-1";
const PAGE = "https://wiki.example.com/page";
const STORAGE_KEY = "omnigent:open-links-in-app";

function offerChromeBrowser(offered: boolean) {
  serverInfo = {
    ...FALLBACK_SERVER_INFO,
    features: { ...FALLBACK_SERVER_INFO.features, chrome_browser: offered },
  };
}

function withInAppBrowser() {
  const openOrNavigate = vi.fn().mockResolvedValue({ ok: true });
  Object.assign(window, {
    omnigentDesktop: { kind: "electron", browserOpenOrNavigate: openOrNavigate },
  });
  return openOrNavigate;
}

function click(modifiers: { metaKey?: boolean; shiftKey?: boolean } = {}) {
  return {
    defaultPrevented: false,
    button: 0,
    shiftKey: modifiers.shiftKey ?? false,
    altKey: false,
    metaKey: modifiers.metaKey ?? false,
    ctrlKey: false,
    preventDefault: vi.fn(),
  };
}

let unregister: (() => void) | null = null;

/** A workspace for the session that takes links into its Chrome browser tab, or refuses them. */
function workspaceTakesLinks(takes = true) {
  const handler = vi.fn(() => takes);
  unregister = registerChromeBrowserLinkHandler(CONV, handler);
  return handler;
}

beforeEach(() => {
  offerChromeBrowser(true);
  vi.spyOn(window, "open").mockReturnValue(null);
});

afterEach(() => {
  unregister?.();
  unregister = null;
  takeChromeBrowserLink(CONV);
  vi.restoreAllMocks();
  delete (window as { omnigentDesktop?: unknown }).omnigentDesktop;
  window.localStorage.clear();
});

describe("revealChromeBrowser", () => {
  it("asks the session's workspace to show the tab, with no page", () => {
    const handler = workspaceTakesLinks();
    expect(revealChromeBrowser(CONV)).toBe(true);
    expect(handler).toHaveBeenCalledWith(null);
    expect(takeChromeBrowserLink(CONV)).toBeNull();
  });

  it("is false with no workspace for the session, or the feature off", () => {
    expect(revealChromeBrowser(CONV)).toBe(false);
    workspaceTakesLinks();
    offerChromeBrowser(false);
    expect(revealChromeBrowser(CONV)).toBe(false);
  });
});

describe("the default browser preference", () => {
  it.each([
    [null, "system"],
    ["false", "system"],
    ["true", "in-app"],
    ["chrome", "chrome"],
  ] as const)("reads the stored %s as %s", (stored, expected) => {
    if (stored !== null) window.localStorage.setItem(STORAGE_KEY, stored);
    expect(readDefaultBrowser()).toBe(expected);
  });

  it("writes the switch's own values for system and in-app", () => {
    writeDefaultBrowser("in-app");
    expect(window.localStorage.getItem(STORAGE_KEY)).toBe("true");
    writeDefaultBrowser("system");
    expect(window.localStorage.getItem(STORAGE_KEY)).toBe("false");
    writeDefaultBrowser("chrome");
    expect(window.localStorage.getItem(STORAGE_KEY)).toBe("chrome");
    // The switch shows a Chrome browser choice as on: it falls back to in-app.
    expect(readOpenLinksInApp()).toBe(true);
    writeOpenLinksInApp(false);
    expect(readDefaultBrowser()).toBe("system");
  });

  it("falls back from Chrome browser to in-app where the server doesn't offer it", () => {
    writeDefaultBrowser("chrome");
    expect(effectiveDefaultBrowser()).toBe("chrome");
    offerChromeBrowser(false);
    expect(effectiveDefaultBrowser()).toBe("in-app");
  });
});

describe("opening a link with Chrome browser as the default", () => {
  beforeEach(() => writeDefaultBrowser("chrome"));

  it("hands it to the session's workspace, not the in-app browser", () => {
    const openOrNavigate = withInAppBrowser();
    const handler = workspaceTakesLinks();

    expect(maybeOpenLinkInApp(CONV, PAGE)).toBe(true);

    expect(handler).toHaveBeenCalledWith(PAGE);
    expect(openOrNavigate).not.toHaveBeenCalled();
  });

  it("falls back to the in-app browser when the workspace can't use the tab", async () => {
    const openOrNavigate = withInAppBrowser();
    workspaceTakesLinks(false);

    expect(maybeOpenLinkInApp(CONV, PAGE)).toBe(true);

    await vi.waitFor(() => expect(openOrNavigate).toHaveBeenCalled());
    expect(openOrNavigate.mock.calls[0][1]).toBe(PAGE);
  });

  it("leaves it to the system browser in a plain browser with no workspace to take it", () => {
    expect(maybeOpenLinkInApp(CONV, PAGE)).toBe(false);
    expect(maybeOpenLinkInApp(undefined, PAGE)).toBe(false);
  });

  it("opens it in the Chrome browser tab on a plain or Mod click, and outside on Shift", () => {
    const handler = workspaceTakesLinks();

    const plain = click();
    followLinkWithPopupFallback(plain, PAGE, CONV);
    const withMod = click({ metaKey: true });
    followLinkWithPopupFallback(withMod, PAGE, CONV);
    const withShift = click({ shiftKey: true });
    followLinkWithPopupFallback(withShift, PAGE, CONV);

    expect(handler).toHaveBeenCalledTimes(2);
    expect(plain.preventDefault).toHaveBeenCalled();
    expect(withMod.preventDefault).toHaveBeenCalled();
    expect(withShift.preventDefault).not.toHaveBeenCalled();
  });

  it("opens it in the in-app browser, as the switch did, where the Chrome browser is off", async () => {
    offerChromeBrowser(false);
    const openOrNavigate = withInAppBrowser();
    const handler = workspaceTakesLinks();

    expect(maybeOpenLinkInApp(CONV, PAGE)).toBe(true);

    expect(handler).not.toHaveBeenCalled();
    await vi.waitFor(() => expect(openOrNavigate).toHaveBeenCalled());
  });
});

describe("without the Chrome browser", () => {
  beforeEach(() => offerChromeBrowser(false));

  it("keeps a plain browser's click as before: a pop-up, and Mod+click left alone", () => {
    writeOpenLinksInApp(true);
    const plain = click();
    followLinkWithPopupFallback(plain, PAGE, CONV);
    const withMod = click({ metaKey: true });
    followLinkWithPopupFallback(withMod, PAGE, CONV);

    expect(plain.preventDefault).toHaveBeenCalled();
    expect(window.open).toHaveBeenCalledWith("about:blank", "_blank");
    expect(withMod.preventDefault).not.toHaveBeenCalled();
  });

  it("routes nothing in-app with the switch off", () => {
    withInAppBrowser();
    writeOpenLinksInApp(false);
    expect(maybeOpenLinkInApp(CONV, PAGE)).toBe(false);
  });
});

describe("a page the Chrome browser tab couldn't open", () => {
  it("opens in the in-app browser on the desktop", async () => {
    const openOrNavigate = withInAppBrowser();
    expect(openLinkOutsideChromeBrowser(CONV, PAGE)).toBe(true);
    await vi.waitFor(() => expect(openOrNavigate).toHaveBeenCalled());
  });

  it("is left to the page in a plain browser, where a late pop-up would be blocked", () => {
    expect(openLinkOutsideChromeBrowser(CONV, PAGE)).toBe(false);
    expect(window.open).not.toHaveBeenCalled();
  });
});

describe("the queue for the session's pane", () => {
  it("holds the latest page until the pane takes it, and tells a listening pane", () => {
    const heard = vi.fn();
    const unsubscribe = onChromeBrowserLinkQueued(CONV, heard);

    queueChromeBrowserLink(CONV, "https://a.example.com/");
    queueChromeBrowserLink(CONV, PAGE);

    expect(heard).toHaveBeenCalledTimes(2);
    expect(takeChromeBrowserLink(CONV)).toBe(PAGE);
    expect(takeChromeBrowserLink(CONV)).toBeNull();
    unsubscribe();
  });
});
