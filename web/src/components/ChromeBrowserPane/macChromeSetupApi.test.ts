// Guards the Mac Chrome tab's sign-in menu: the deployment's setting as the pane reads it, which
// pages need a sign-in (and that no pattern can stall the UI thread), and the desktop calls the
// menu makes. The server route and the desktop bridge are the fakes.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { settingsRouteTable } from "@/test/settingsPageRoutes";
import type { MacChromeViewerBridge } from "@/lib/macChrome";
import {
  type DeploymentSignInSetting,
  deploymentSignInSetting,
  macChromeNeedsSetup,
  macChromeSetupBackend,
} from "./macChromeSetupApi";

const SETTING_URL = "/v1/chrome_browser/profile_setup";
const NOTHING: DeploymentSignInSetting = {
  copySignInDomains: [],
  setupStartUrl: null,
  needsSetup: { patterns: [], match: "regex" },
  firstSetup: { patterns: [], match: "regex" },
};

function fakeBridge(): MacChromeViewerBridge {
  return {
    version: 1,
    deviceId: vi.fn(async () => "mac-this"),
    consent: vi.fn(async () => null),
    agent: vi.fn(),
    attachViewer: vi.fn(),
    signInStatus: vi.fn(async () => ({
      status: "idle",
      setup_completed_at: "2026-12-18T00:00:00.000Z",
    })),
    signIn: vi.fn(async () => ({ status: "started", close_when_done: true })),
    cancelSignIn: vi.fn(async () => ({ status: "ok" })),
    previewCopySignIns: vi.fn(async (domains: string[]) => ({
      status: "ok",
      domains,
      source_profile: "Work",
    })),
    copySignIns: vi.fn(async (domains: string[]) => ({
      status: "ok",
      copied: 3,
      domains,
      domains_copied: domains,
    })),
    resetBrowser: vi.fn(async () => ({ status: "ok" })),
  };
}

let network = settingsRouteTable([]);
beforeEach(() => {
  network = settingsRouteTable([]);
  vi.stubGlobal("fetch", network.fetch);
});
afterEach(() => vi.unstubAllGlobals());

describe("deploymentSignInSetting", () => {
  it("reads the server's sites and start page", async () => {
    network.set({
      url: SETTING_URL,
      body: {
        deployment: {
          copy_sign_in_domains: ["example.com", 7, "sso.example.com"],
          setup_start_url: "https://sso.example.com/",
        },
      },
    });
    expect(await deploymentSignInSetting()).toEqual({
      copySignInDomains: ["example.com", "sso.example.com"],
      setupStartUrl: "https://sso.example.com/",
      needsSetup: { patterns: [], match: "regex" },
      firstSetup: { patterns: [], match: "regex" },
    });
  });

  it("lists nothing without a setting, or on a server without the route", async () => {
    network.set({ url: SETTING_URL, body: { deployment: null } });
    expect(await deploymentSignInSetting()).toEqual(NOTHING);
    network.set({ url: SETTING_URL, body: { detail: "Not Found" }, status: 404 });
    expect(await deploymentSignInSetting()).toEqual(NOTHING);
  });
});

describe("macChromeNeedsSetup", () => {
  const setting = (fields: Partial<DeploymentSignInSetting>): DeploymentSignInSetting =>
    ({
      ...NOTHING,
      setupStartUrl: "https://sso.example.com/start",
      ...fields,
    }) as DeploymentSignInSetting;

  it("reads the server's patterns, as the host's runner does", async () => {
    network.set({
      url: SETTING_URL,
      body: {
        deployment: {
          setup_start_url: "https://sso.example.com/start",
          needs_setup_patterns: ["https://sso\\.example\\.com/login.*"],
          first_setup_patterns: ["https://app.example.com/welcome"],
          first_setup_match: "prefix",
        },
      },
    });
    const read = await deploymentSignInSetting();
    expect(macChromeNeedsSetup(read, "https://sso.example.com/login?next=/", true)).toBe(true);
    expect(macChromeNeedsSetup(read, "https://app.example.com/welcome", false)).toBe(true);
    // First-setup pages stop counting once a sign-in has finished.
    expect(macChromeNeedsSetup(read, "https://app.example.com/welcome", true)).toBe(false);
    expect(macChromeNeedsSetup(read, "https://app.example.com/home", false)).toBe(false);
    // Without a sign-in start page, no page needs a sign-in.
    expect(
      macChromeNeedsSetup({ ...read, setupStartUrl: null }, "https://sso.example.com/login", true),
    ).toBe(false);
  });

  it("matches a whole address, and a bare-origin prefix only up to the host", () => {
    const regex = setting({
      needsSetup: { patterns: ["https://sso\\.example\\.com/.*"], match: "regex" },
    });
    expect(macChromeNeedsSetup(regex, "https://sso.example.com.evil.test/", false)).toBe(false);
    const prefix = setting({
      needsSetup: { patterns: ["https://sso.example.com"], match: "prefix" },
    });
    expect(macChromeNeedsSetup(prefix, "https://sso.example.com/login", false)).toBe(true);
    expect(macChromeNeedsSetup(prefix, "https://sso.example.com.evil.test/", false)).toBe(false);
    // A pattern JS can't read never matches.
    const broken = setting({ needsSetup: { patterns: ["(?#comment)a("], match: "regex" } });
    expect(macChromeNeedsSetup(broken, "a", false)).toBe(false);
  });

  it("reads the Python syntax servers use: inline flags, named groups, \\Z", () => {
    const python = setting({
      needsSetup: {
        patterns: [
          "(?i)https://accounts\\.google\\.com/.*",
          "https://(?P<h>sso|idp)\\.example\\.com/.*",
          "https://login\\.example\\.com/done\\Z",
          "https://sso\\.example\\.com/(signin|remediate).*",
          "https://[^/]+\\.idp\\.example\\.com/.*",
        ],
        match: "regex",
      },
    });
    for (const url of [
      "https://ACCOUNTS.google.com/x",
      "https://idp.example.com/start",
      "https://login.example.com/done",
      "https://sso.example.com/remediate?x=1",
      "https://tenant.idp.example.com/login",
    ]) {
      expect(macChromeNeedsSetup(python, url, false), url).toBe(true);
    }
  });

  it("runs only patterns of its safe grammar, and none on a huge address", () => {
    // Each could take long to fail on an address a page chooses, so none runs here: not even on
    // the address it would match, which proves it was skipped rather than run and failed.
    const risky: [string, string][] = [
      ["https://(a+)+x", "https://aaax"],
      ["https://example\\.test/(a|aa)+x", "https://example.test/aax"],
      ["https://example\\.test/(a|aa)(a|aa)(a|aa)x", "https://example.test/aaax"],
      ["https://example\\.test/a?a?a?a?a?a?a?a?aaaaaaaax", "https://example.test/aaaaaaaax"],
      ["https://example\\.test/.*a.*a.*a.*b", "https://example.test/aaab"],
      ["https://(?P<h>sso)\\.example\\.com/(?P=h)/.*", "https://sso.example.com/sso/x"],
      ["https://example\\.test/(?=a)a.*", "https://example.test/ab"],
    ];
    for (const [pattern, matching] of risky) {
      expect(
        new RegExp(`^(?:${pattern.replace("(?P<h>", "(?<h>").replace("(?P=h)", "\\k<h>")})$`).test(
          matching,
        ),
        pattern,
      ).toBe(true);
      const one = setting({ needsSetup: { patterns: [pattern], match: "regex" } });
      expect(macChromeNeedsSetup(one, matching, false), pattern).toBe(false);
      const started = performance.now();
      macChromeNeedsSetup(one, `https://example.test/${"a".repeat(36)}!`, false);
      expect(performance.now() - started, pattern).toBeLessThan(50);
    }
    const any = setting({ needsSetup: { patterns: ["https://.*"], match: "regex" } });
    expect(macChromeNeedsSetup(any, "https://example.com/", false)).toBe(true);
    expect(macChromeNeedsSetup(any, `https://example.com/${"x".repeat(3000)}`, false)).toBe(false);
  });

  it("compares a literal pattern as text", () => {
    const literal = setting({
      needsSetup: { patterns: ["https://sso\\.example\\.com/login.*"], match: "regex" },
    });
    expect(macChromeNeedsSetup(literal, "https://sso.example.com/login?next=/", false)).toBe(true);
    expect(macChromeNeedsSetup(literal, "https://ssoXexample.com/login", false)).toBe(false);
  });
});

describe("macChromeSetupBackend", () => {
  const setting = async (): Promise<DeploymentSignInSetting> => ({
    ...NOTHING,
    copySignInDomains: ["example.com"],
    setupStartUrl: "https://sso.example.com/",
  });

  it("opens the window at the chosen page, else the server's start page, and cancels it", async () => {
    const bridge = fakeBridge();
    const backend = macChromeSetupBackend(bridge, setting);
    expect(await backend.startSetup("conv_1", "https://chosen.example.com/")).toEqual({
      status: "started",
      closeWhenDone: true,
    });
    await backend.startSetup("conv_1");
    expect(vi.mocked(bridge.signIn).mock.calls.map(([url]) => url)).toEqual([
      "https://chosen.example.com/",
      "https://sso.example.com/",
    ]);
    // Each call names the account, whose own Mac Chrome profile it is.
    expect(vi.mocked(bridge.signIn).mock.calls[0][1]).toEqual({ userId: expect.any(String) });
    expect(await backend.getSetup("conv_1")).toEqual({
      status: "idle",
      setupCompletedAt: "2026-12-18T00:00:00.000Z",
    });
    expect((await backend.cancelSetup("conv_1")).status).toBe("ok");
    expect((await backend.reset("conv_1")).status).toBe("ok");
    expect(
      [bridge.cancelSignIn, bridge.resetBrowser].map((call) => vi.mocked(call).mock.calls.length),
    ).toEqual([1, 1]);
  });

  it("previews the server's sites and copies the user's choice", async () => {
    const bridge = fakeBridge();
    const backend = macChromeSetupBackend(bridge, setting);
    const preview = await backend.previewCopy("conv_1");
    expect(bridge.previewCopySignIns).toHaveBeenCalledWith(["example.com"], {
      userId: expect.any(String),
    });
    expect([preview.status, preview.domains, preview.sourceProfile]).toEqual([
      "ok",
      ["example.com"],
      "Work",
    ]);
    const copied = await backend.copy("conv_1", ["example.com", "added.example.org"]);
    expect([copied.copied, copied.domainsCopied]).toEqual([
      3,
      ["example.com", "added.example.org"],
    ]);
  });

  it("says the desktop didn't answer, not that the server answered 200", async () => {
    const bridge = fakeBridge();
    vi.mocked(bridge.resetBrowser).mockResolvedValue(undefined as never);
    const result = await macChromeSetupBackend(bridge, setting).reset("conv_1");
    expect(result).toEqual({ status: "error", error: "The desktop app didn't answer. Try again." });
  });

  it("turns a bridge failure into an error the dialog shows", async () => {
    const bridge = fakeBridge();
    vi.mocked(bridge.resetBrowser).mockRejectedValue(new Error("No handler registered"));
    const result = await macChromeSetupBackend(bridge, setting).reset("conv_1");
    expect(result.status).toBe("error");
    expect(result.error).toBeTruthy();
  });
});
