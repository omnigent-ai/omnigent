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
          "https://(?P<h>sso)\\.example\\.com/(?P=h)/.*",
          "https://login\\.example\\.com/done\\Z",
        ],
        match: "regex",
      },
    });
    expect(macChromeNeedsSetup(python, "https://ACCOUNTS.google.com/x", false)).toBe(true);
    expect(macChromeNeedsSetup(python, "https://sso.example.com/sso/start", false)).toBe(true);
    expect(macChromeNeedsSetup(python, "https://login.example.com/done", false)).toBe(true);
  });

  it("never runs a pattern that could backtrack, or on a huge address", () => {
    const risky = setting({ needsSetup: { patterns: ["https://(a+)+x"], match: "regex" } });
    const started = performance.now();
    expect(macChromeNeedsSetup(risky, `https://${"a".repeat(40)}!`, false)).toBe(false);
    expect(performance.now() - started).toBeLessThan(50);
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

  it("covers no page without a sign-in start page", () => {
    const noStart = setting({
      setupStartUrl: null,
      needsSetup: { patterns: [".*"], match: "regex" },
    });
    expect(macChromeNeedsSetup(noStart, "https://example.com/", false)).toBe(false);
  });
});

describe("macChromeSetupBackend", () => {
  const setting = async (): Promise<DeploymentSignInSetting> => ({
    ...NOTHING,
    copySignInDomains: ["example.com"],
    setupStartUrl: "https://sso.example.com/",
  });

  it("offers both ways to sign in", async () => {
    const backend = macChromeSetupBackend(fakeBridge(), setting);
    expect(await backend.menuOptions("conv_1")).toEqual({ signIn: true, copySignIns: true });
  });

  it("opens the window at the chosen page, else the server's start page", async () => {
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

  it("resets and cancels on the desktop", async () => {
    const bridge = fakeBridge();
    const backend = macChromeSetupBackend(bridge, setting);
    expect((await backend.reset("conv_1")).status).toBe("ok");
    expect((await backend.cancelSetup("conv_1")).status).toBe("ok");
    expect(bridge.resetBrowser).toHaveBeenCalledOnce();
    expect(bridge.cancelSignIn).toHaveBeenCalledOnce();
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
