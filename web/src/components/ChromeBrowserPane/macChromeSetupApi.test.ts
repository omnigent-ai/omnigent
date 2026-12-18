import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { settingsRouteTable } from "@/test/settingsPageRoutes";
import type { MacChromeViewerBridge } from "./macChromeLocalSocket";
import { deploymentSignInSetting, macChromeSetupBackend } from "./macChromeSetupApi";

const SETTING_URL = "/v1/chrome_browser/profile_setup";

function fakeBridge(): MacChromeViewerBridge {
  return {
    version: 1,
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
    });
  });

  it("lists nothing without a setting, or on a server without the route", async () => {
    network.set({ url: SETTING_URL, body: { deployment: null } });
    expect(await deploymentSignInSetting()).toEqual({ copySignInDomains: [], setupStartUrl: null });
    network.set({ url: SETTING_URL, body: { detail: "Not Found" }, status: 404 });
    expect(await deploymentSignInSetting()).toEqual({ copySignInDomains: [], setupStartUrl: null });
  });
});

describe("macChromeSetupBackend", () => {
  const setting = async () => ({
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

  it("turns a bridge failure into an error the dialog shows", async () => {
    const bridge = fakeBridge();
    vi.mocked(bridge.resetBrowser).mockRejectedValue(new Error("No handler registered"));
    const result = await macChromeSetupBackend(bridge, setting).reset("conv_1");
    expect(result.status).toBe("error");
    expect(result.error).toBeTruthy();
  });
});
