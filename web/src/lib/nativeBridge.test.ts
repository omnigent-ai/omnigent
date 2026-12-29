import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  applyMacElectronShellAttribute,
  getNativeNotificationMode,
  getNativeNotificationSettings,
  setNativeNotificationSettings,
  previewNativeNotificationSound,
  openNativeNotificationSettings,
  checkDbcert,
  closeDesktopWindow,
  confirmDesktopQuit,
  onDesktopCommand,
  reportConversationShown,
  openDesktopSessionWindow,
  setDesktopCommandState,
  shellRoutesDesktopCommands,
  startSystemDictation,
  supportsDesktopCommands,
  supportsDesktopSessionWindows,
  supportsSystemDictation,
  getServerPicker,
  getWidenWindowForRightSidebar,
  hasDbcertPreflightBridge,
  isAndroidShell,
  isElectronShell,
  isIOSShell,
  isNativeShell,
  nativeNotify,
  onNativeNotificationModeChanged,
  refreshDbcert,
  reportRightSidebarVisibility,
  resetRightSidebarWindowTracking,
  onNativeNotificationActivated,
  onNativeSidebarDrag,
  PRE_MANIFEST_BASELINE,
  resetOnboardingRunnerForTests,
  type ServerManifest,
  serverManifestOf,
  setBadgeCount as bridgeSetBadge,
  setNativeServerSwitcherHidden,
  setThemeSource,
  setWidenWindowForRightSidebar,
  supportsNativeServerPicker,
  supportsArcaConnect,
  supportsBrowser,
  supportsWidenWindowForRightSidebar,
  trustedRemoteHostsBridge,
  runAuthDebugAction,
  switchServer,
  takeOnboardingRunner,
} from "./nativeBridge";

// The Electron preload bridge mock, installed on window.omnigentDesktop.
const electronSetBadge = vi.fn();
const electronNotify = vi.fn().mockResolvedValue(true);
const electronUnsubscribe = vi.fn();
const electronOnNotificationActivated = vi.fn().mockReturnValue(electronUnsubscribe);
const electronSetColorScheme = vi.fn();
const electronGetNotificationMode = vi.fn().mockResolvedValue("always");
const electronNotificationModeUnsubscribe = vi.fn();
const electronOnNotificationModeChanged = vi
  .fn()
  .mockReturnValue(electronNotificationModeUnsubscribe);

// The iOS WKWebView bridge mock, installed on window.omnigentNative.
const iosSetBadge = vi.fn();
const iosNotify = vi.fn().mockResolvedValue(true);
const iosUnsubscribe = vi.fn();
const iosOnNotificationActivated = vi.fn().mockReturnValue(iosUnsubscribe);
const iosOnSidebarDragUnsubscribe = vi.fn();
const iosOnSidebarDrag = vi.fn().mockReturnValue(iosOnSidebarDragUnsubscribe);
const iosSetServerSwitcherHidden = vi.fn();
const iosSetSidebarOpen = vi.fn();
const iosGetServerPicker = vi.fn();
const iosSwitchServer = vi.fn().mockResolvedValue(undefined);

// The Android WebView bridge mock, installed on window.omnigentNative. The MVP
// Android shell exposes the shell-agnostic subset (notifications + badge); the
// optional iOS-only chrome (sidebar drag, server switcher, view mode) is absent.
const androidSetBadge = vi.fn();
const androidNotify = vi.fn().mockResolvedValue(true);
const androidUnsubscribe = vi.fn();
const androidOnNotificationActivated = vi.fn().mockReturnValue(androidUnsubscribe);
const androidSetColorScheme = vi.fn();

/**
 * Simulate running inside / outside the Electron shell via the preload key.
 * `withClickRouting` toggles the optional `onNotificationActivated` method so
 * tests can also exercise a shell too old to support click routing.
 * `withBrowser` toggles the optional `browserOpenOrNavigate` method — the
 * capability marker `supportsBrowser()` probes; off by default so it stands in
 * for a desktop build that predates the embedded browser feature.
 */
function setElectron(on: boolean, withClickRouting = true, withBrowser = false): void {
  if (on) {
    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      setBadgeCount: (...args: unknown[]) => electronSetBadge(...args),
      setColorScheme: (...args: unknown[]) => electronSetColorScheme(...args),
      notify: (...args: unknown[]) => electronNotify(...args),
      getNotificationMode: () => electronGetNotificationMode(),
      onNotificationModeChanged: (...args: unknown[]) => electronOnNotificationModeChanged(...args),
      ...(withClickRouting
        ? {
            onNotificationActivated: (...args: unknown[]) =>
              electronOnNotificationActivated(...args),
          }
        : {}),
      ...(withBrowser ? { browserOpenOrNavigate: () => Promise.resolve({ ok: true }) } : {}),
    };
  } else {
    delete (window as unknown as Record<string, unknown>).omnigentDesktop;
  }
}

/**
 * Simulate running inside / outside the iOS shell via the WKWebView bridge.
 * `withServerPicker` toggles the optional server-picker trio so tests can also
 * exercise a shell too old to host the sidebar picker (which then keeps its
 * own floating pill).
 */
function setIOS(on: boolean, withClickRouting = true, withServerPicker = false): void {
  if (on) {
    (window as unknown as Record<string, unknown>).omnigentNative = {
      kind: "ios",
      setBadgeCount: (...args: unknown[]) => iosSetBadge(...args),
      notify: (...args: unknown[]) => iosNotify(...args),
      setServerSwitcherHidden: (...args: unknown[]) => iosSetServerSwitcherHidden(...args),
      setSidebarOpen: (...args: unknown[]) => iosSetSidebarOpen(...args),
      onSidebarDrag: (...args: unknown[]) => iosOnSidebarDrag(...args),
      ...(withClickRouting
        ? {
            onNotificationActivated: (...args: unknown[]) => iosOnNotificationActivated(...args),
          }
        : {}),
      ...(withServerPicker
        ? {
            getServerPicker: (...args: unknown[]) => iosGetServerPicker(...args),
            switchServer: (...args: unknown[]) => iosSwitchServer(...args),
            openServerSetup: () => {},
          }
        : {}),
    };
  } else {
    delete (window as unknown as Record<string, unknown>).omnigentNative;
  }
}

/** Simulate running inside / outside the Android shell via the WebView bridge. */
function setAndroid(on: boolean, withClickRouting = true): void {
  if (on) {
    (window as unknown as Record<string, unknown>).omnigentNative = {
      kind: "android",
      setBadgeCount: (...args: unknown[]) => androidSetBadge(...args),
      setColorScheme: (...args: unknown[]) => androidSetColorScheme(...args),
      notify: (...args: unknown[]) => androidNotify(...args),
      ...(withClickRouting
        ? {
            onNotificationActivated: (...args: unknown[]) =>
              androidOnNotificationActivated(...args),
          }
        : {}),
    };
  } else {
    delete (window as unknown as Record<string, unknown>).omnigentNative;
  }
}

beforeEach(() => {
  vi.clearAllMocks();
  electronNotify.mockResolvedValue(true);
  iosNotify.mockResolvedValue(true);
  androidNotify.mockResolvedValue(true);
});

afterEach(() => {
  setElectron(false);
  setIOS(false);
  setAndroid(false);
});

describe("dbcert preflight bridge", () => {
  it("forwards local-only renewal options without changing ordinary refresh calls", async () => {
    const nativeRefresh = vi.fn().mockResolvedValue({ ok: true });
    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      refreshDbcert: nativeRefresh,
    };
    expect(await refreshDbcert({ skipArcaSync: true })).toEqual({ ok: true });
    expect(nativeRefresh).toHaveBeenLastCalledWith({ skipArcaSync: true });
    expect(await refreshDbcert()).toEqual({ ok: true });
    expect(nativeRefresh).toHaveBeenLastCalledWith();
  });

  it("detects older shells and browsers without the new method", async () => {
    setElectron(false);
    expect(hasDbcertPreflightBridge()).toBe(false);
    expect((await checkDbcert()).ok).toBe(false);
    setElectron(true);
    expect(hasDbcertPreflightBridge()).toBe(false);
    expect((await checkDbcert()).ok).toBe(false);
  });

  it.each(["checkDbcert", "refreshDbcert", "ensureDbcert"])(
    "requires both checking and refresh, not just %s",
    (method) => {
      (window as unknown as Record<string, unknown>).omnigentDesktop = {
        kind: "electron",
        [method]: vi.fn(),
      };
      expect(hasDbcertPreflightBridge()).toBe(false);
    },
  );

  it("passes through the native result and turns an IPC failure into a retryable error", async () => {
    const nativeCheck = vi.fn().mockResolvedValue({ ok: true, valid: false });
    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      checkDbcert: nativeCheck,
      refreshDbcert: vi.fn(),
    };
    expect(hasDbcertPreflightBridge()).toBe(true);
    expect(await checkDbcert()).toEqual({ ok: true, valid: false });
    nativeCheck.mockResolvedValueOnce({ ok: true, valid: true });
    expect(await checkDbcert()).toEqual({ ok: true, valid: true });
    nativeCheck.mockRejectedValue(new Error("IPC channel closed"));
    expect(await checkDbcert()).toEqual({
      ok: false,
      error: "Couldn't check your laptop's dbcert. Try again.",
    });
  });
});

describe("supportsArcaConnect", () => {
  it("is true only when the desktop shell offers the Arca connect", () => {
    setElectron(false);
    expect(supportsArcaConnect()).toBe(false);
    // An older desktop shell without the method.
    setElectron(true);
    expect(supportsArcaConnect()).toBe(false);
    (
      window as unknown as { omnigentDesktop: Record<string, unknown> }
    ).omnigentDesktop.connectArcaHost = () => Promise.resolve({ ok: true });
    expect(supportsArcaConnect()).toBe(true);
  });
});

describe("takeOnboardingRunner", () => {
  const shellTake = vi.fn<() => Promise<"local" | "remote" | null>>();

  beforeEach(() => {
    resetOnboardingRunnerForTests();
    // Like the shell, answer once and then report nothing.
    shellTake.mockReset().mockResolvedValueOnce("remote").mockResolvedValue(null);
    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      takeOnboardingRunner: () => shellTake(),
    };
  });

  it("shares one shell read between consumers", async () => {
    expect(await takeOnboardingRunner("hostPicker")).toBe("remote");
    expect(await takeOnboardingRunner("importReview")).toBe("remote");
    expect(shellTake).toHaveBeenCalledOnce();
  });

  it("shares a read still in flight", async () => {
    let answer: (runner: "local" | "remote" | null) => void = () => {};
    shellTake.mockReset().mockReturnValueOnce(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const picker = takeOnboardingRunner("hostPicker");
    const review = takeOnboardingRunner("importReview");
    answer("local");
    expect(await Promise.all([picker, review])).toEqual(["local", "local"]);
    expect(shellTake).toHaveBeenCalledOnce();
  });

  it("hands each consumer the runner only once per page load", async () => {
    expect(await takeOnboardingRunner("importReview")).toBe("remote");
    expect(await takeOnboardingRunner("importReview")).toBeNull();
    expect(await takeOnboardingRunner("hostPicker")).toBe("remote");
    expect(await takeOnboardingRunner("hostPicker")).toBeNull();
  });

  it("resolves null when the shell read fails or there's no shell", async () => {
    shellTake.mockReset().mockRejectedValue(new Error("ipc down"));
    expect(await takeOnboardingRunner("hostPicker")).toBeNull();
    resetOnboardingRunnerForTests();
    // An older shell without the handoff.
    (window as unknown as Record<string, unknown>).omnigentDesktop = { kind: "electron" };
    expect(await takeOnboardingRunner("hostPicker")).toBeNull();
    resetOnboardingRunnerForTests();
    setElectron(false);
    expect(await takeOnboardingRunner("hostPicker")).toBeNull();
  });
});

describe("isNativeShell / isElectronShell", () => {
  it("are false in a plain browser (no preload bridge)", () => {
    setElectron(false);
    expect(isElectronShell()).toBe(false);
    expect(isIOSShell()).toBe(false);
    expect(isNativeShell()).toBe(false);
  });

  it("are true when the Electron preload bridge is present", () => {
    setElectron(true);
    expect(isElectronShell()).toBe(true);
    expect(isIOSShell()).toBe(false);
    expect(isNativeShell()).toBe(true);
  });

  it("treats the iOS bridge as native but not Electron", () => {
    setIOS(true);
    expect(isElectronShell()).toBe(false);
    expect(isIOSShell()).toBe(true);
    expect(isNativeShell()).toBe(true);
  });

  it("treats the Android bridge as native but not Electron or iOS", () => {
    setAndroid(true);
    expect(isElectronShell()).toBe(false);
    expect(isIOSShell()).toBe(false);
    expect(isAndroidShell()).toBe(true);
    expect(isNativeShell()).toBe(true);
  });

  it("does not mistake the iOS bridge for Android (or vice versa)", () => {
    setIOS(true);
    expect(isAndroidShell()).toBe(false);
    setIOS(false);
    setAndroid(true);
    expect(isIOSShell()).toBe(false);
  });

  it("reports no Android shell in a plain browser", () => {
    setAndroid(false);
    expect(isAndroidShell()).toBe(false);
  });

  it("ignore a bridge with the wrong discriminator", () => {
    (window as unknown as Record<string, unknown>).omnigentDesktop = { kind: "nope" };
    (window as unknown as Record<string, unknown>).omnigentNative = { kind: "nope" };
    expect(isElectronShell()).toBe(false);
    expect(isIOSShell()).toBe(false);
    expect(isAndroidShell()).toBe(false);
    expect(isNativeShell()).toBe(false);
    delete (window as unknown as Record<string, unknown>).omnigentDesktop;
    delete (window as unknown as Record<string, unknown>).omnigentNative;
  });
});

describe("applyMacElectronShellAttribute", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    document.documentElement.removeAttribute("data-electron-mac");
  });

  function setUserAgent(ua: string): void {
    vi.spyOn(window.navigator, "userAgent", "get").mockReturnValue(ua);
  }

  it("marks <html> in the macOS Electron shell", () => {
    setElectron(true);
    setUserAgent("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Electron/40.0.0");
    applyMacElectronShellAttribute();
    expect(document.documentElement).toHaveAttribute("data-electron-mac", "true");
  });

  it("leaves <html> unmarked in Electron on other platforms", () => {
    setElectron(true);
    setUserAgent("Mozilla/5.0 (Windows NT 10.0; Win64; x64) Electron/40.0.0");
    applyMacElectronShellAttribute();
    expect(document.documentElement).not.toHaveAttribute("data-electron-mac");
  });

  it("leaves <html> unmarked in a plain macOS browser", () => {
    setElectron(false);
    setUserAgent("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/148.0.0.0");
    applyMacElectronShellAttribute();
    expect(document.documentElement).not.toHaveAttribute("data-electron-mac");
  });
});

describe("native notification mode", () => {
  it("forwards settings and actions on a current desktop app", async () => {
    setElectron(true);
    const saved = {
      mode: "always" as const,
      soundEnabled: true,
      soundName: "Ping",
      sounds: ["Ping"],
    };
    const desktop = (window as unknown as { omnigentDesktop: Record<string, unknown> })
      .omnigentDesktop;
    desktop.getNotificationSettings = vi.fn().mockResolvedValue(saved);
    desktop.setNotificationSettings = vi.fn().mockResolvedValue(saved);
    desktop.previewNotificationSound = vi.fn().mockResolvedValue(undefined);
    desktop.openNotificationSettings = vi.fn().mockResolvedValue(undefined);
    await expect(getNativeNotificationSettings()).resolves.toEqual(saved);
    await expect(setNativeNotificationSettings({ mode: "always" })).resolves.toEqual(saved);
    expect(desktop.setNotificationSettings).toHaveBeenCalledWith({ mode: "always" });
    await previewNativeNotificationSound("Ping");
    expect(desktop.previewNotificationSound).toHaveBeenCalledWith("Ping");
    await openNativeNotificationSettings();
    expect(desktop.openNotificationSettings).toHaveBeenCalledOnce();
  });

  it("reports notification settings methods unavailable on old shells", async () => {
    setElectron(true);
    await expect(getNativeNotificationSettings()).resolves.toBeNull();
    await expect(setNativeNotificationSettings({ mode: "always" })).rejects.toThrow(
      /Update the desktop app/,
    );
  });

  it("preserves a notification settings save rejection from a current shell", async () => {
    setElectron(true);
    const desktop = (window as unknown as { omnigentDesktop: Record<string, unknown> })
      .omnigentDesktop;
    desktop.setNotificationSettings = vi.fn().mockRejectedValue(new Error("settings write failed"));

    await expect(setNativeNotificationSettings({ mode: "always" })).rejects.toThrow(
      /settings write failed/,
    );
  });
  it("reads and subscribes to the Electron preference", async () => {
    setElectron(true);
    const callback = vi.fn();

    await expect(getNativeNotificationMode()).resolves.toBe("always");
    const unsubscribe = onNativeNotificationModeChanged(callback);

    const forwarded = electronOnNotificationModeChanged.mock.calls[0][0];
    forwarded("always");
    expect(callback).toHaveBeenCalledWith("always");
    expect(unsubscribe).toBe(electronNotificationModeUnsubscribe);
  });

  it("falls back to when-away outside a current Electron shell", async () => {
    setElectron(false);
    await expect(getNativeNotificationMode()).resolves.toBe("when-away");
    expect(onNativeNotificationModeChanged(vi.fn())).toEqual(expect.any(Function));
  });
});

describe("supportsBrowser", () => {
  it("is false in a plain browser (no preload bridge)", () => {
    setElectron(false);
    expect(supportsBrowser()).toBe(false);
  });

  it("is false on an Electron shell too old for the browser bridge", () => {
    // Electron shell present, but no `browserOpenOrNavigate` method — mirrors an
    // installed desktop build that predates the embedded browser feature.
    setElectron(true, true, false);
    expect(isElectronShell()).toBe(true);
    expect(supportsBrowser()).toBe(false);
  });

  it("is true when the shell exposes the browser bridge", () => {
    setElectron(true, true, true);
    expect(supportsBrowser()).toBe(true);
  });

  it("is false under a non-Electron native shell (iOS)", () => {
    setIOS(true);
    expect(supportsBrowser()).toBe(false);
  });
});

describe("trustedRemoteHostsBridge", () => {
  it("is null in a plain browser and on a shell too old for the bridge", () => {
    setElectron(false);
    expect(trustedRemoteHostsBridge()).toBeNull();
    setElectron(true);
    expect(trustedRemoteHostsBridge()).toBeNull();
  });

  it("exposes list, add, and remove when the shell offers them", async () => {
    const list = vi.fn().mockResolvedValue({ ok: true, hosts: [] });
    const add = vi.fn();
    const remove = vi.fn();
    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      getTrustedRemoteHosts: list,
      addTrustedRemoteHost: add,
      removeTrustedRemoteHost: remove,
    };
    const bridge = trustedRemoteHostsBridge();
    expect(bridge).not.toBeNull();
    await bridge!.list();
    expect(list).toHaveBeenCalledOnce();
    await bridge!.add("https://server.example.com/", "example-host");
    expect(add).toHaveBeenCalledWith("https://server.example.com/", "example-host");
    await bridge!.remove("https://server.example.com/", "example-host");
    expect(remove).toHaveBeenCalledWith("https://server.example.com/", "example-host");
  });
});

describe("serverManifestOf", () => {
  it("returns the baseline off-shell (no picker payload at all)", () => {
    expect(serverManifestOf(null)).toEqual(PRE_MANIFEST_BASELINE);
  });

  it("returns the baseline when an older shell omits the manifest", () => {
    // A shell that predates the manifest still sends currentOrigin/recents —
    // it just has no serverManifest field. That must read as "pre-manifest",
    // not crash or yield undefined, so a new SPA runs on an old shell.
    const info = {
      currentOrigin: "http://localhost:6767",
      recentServers: ["http://localhost:6767/"],
    };
    expect(serverManifestOf(info)).toEqual(PRE_MANIFEST_BASELINE);
    expect(serverManifestOf(info).manifestVersion >= 1).toBe(false);
  });

  it("passes through a manifest the shell forwarded", () => {
    const manifest = {
      manifestVersion: 1,
      serverVersion: "0.6.0",
      minDesktopVersion: null,
      ui: { server_picker: "sidebar" },
    };
    expect(
      serverManifestOf({
        currentOrigin: "http://localhost:6767",
        recentServers: [],
        serverManifest: manifest,
      }),
    ).toBe(manifest);
  });

  it("keeps a newer envelope usable (gates are >=, never ===)", () => {
    const result = serverManifestOf({
      currentOrigin: "http://localhost:6767",
      recentServers: [],
      serverManifest: {
        manifestVersion: 99,
        serverVersion: "9.9.9",
        minDesktopVersion: null,
        ui: { server_picker: "some-future-shape" },
      },
    });
    expect(result.manifestVersion >= 1).toBe(true);
    expect(result.ui.server_picker).toBe("some-future-shape");
  });

  it("falls back to the baseline on a malformed manifest", () => {
    // Crosses an IPC boundary from a shell of unknown vintage, so a bad
    // manifestVersion degrades instead of producing NaN comparisons.
    const result = serverManifestOf({
      currentOrigin: "http://localhost:6767",
      recentServers: [],
      serverManifest: { manifestVersion: "1" } as unknown as ServerManifest,
    });
    expect(result).toEqual(PRE_MANIFEST_BASELINE);
  });
});

describe("setThemeSource", () => {
  it("routes the selected system theme through the Electron bridge", () => {
    setElectron(true);
    setThemeSource("system");
    expect(electronSetColorScheme).toHaveBeenCalledWith("system");
  });

  it("routes an explicit selected theme through the Electron bridge", () => {
    setElectron(true);
    setThemeSource("dark");
    expect(electronSetColorScheme).toHaveBeenCalledWith("dark");
  });

  it("routes the selected theme through the Android bridge", () => {
    setAndroid(true);
    setThemeSource("light");
    expect(androidSetColorScheme).toHaveBeenCalledWith("light");
  });

  it("routes the selected theme through the Android bridge over Electron legacy", () => {
    setElectron(true);
    (
      window as unknown as { omnigentNative?: { kind: string; setColorScheme?: unknown } }
    ).omnigentNative = undefined;
    setThemeSource("system");
    expect(electronSetColorScheme).toHaveBeenCalledWith("system");
  });
});

describe("nativeNotify", () => {
  it("returns false and never touches the bridge outside the shell", async () => {
    setElectron(false);
    // Proves the browser path is a no-op: caller falls back to web Notification.
    await expect(nativeNotify({ title: "x", body: "y" })).resolves.toBe(false);
    expect(electronNotify).not.toHaveBeenCalled();
  });

  it("routes the notification through the Electron bridge with title+body", async () => {
    setElectron(true);
    await expect(nativeNotify({ title: "Session 1", body: "done" })).resolves.toBe(true);
    expect(electronNotify).toHaveBeenCalledWith({
      title: "Session 1",
      body: "done",
      navigatePath: undefined,
    });
  });

  it("routes the notification through the iOS bridge when present", async () => {
    setIOS(true);
    await expect(nativeNotify({ title: "Session 1", body: "done" })).resolves.toBe(true);
    expect(iosNotify).toHaveBeenCalledWith({
      title: "Session 1",
      body: "done",
      navigatePath: undefined,
    });
    expect(electronNotify).not.toHaveBeenCalled();
  });

  it("routes the notification through the Android bridge when present", async () => {
    setAndroid(true);
    await expect(nativeNotify({ title: "Session 1", body: "done" })).resolves.toBe(true);
    expect(androidNotify).toHaveBeenCalledWith({
      title: "Session 1",
      body: "done",
      navigatePath: undefined,
    });
    expect(electronNotify).not.toHaveBeenCalled();
  });

  it("forwards navigatePath so the shell can route on click", async () => {
    setElectron(true);
    await nativeNotify({ title: "Session 1", body: "done", navigatePath: "/c/a" });
    expect(electronNotify).toHaveBeenCalledWith({
      title: "Session 1",
      body: "done",
      navigatePath: "/c/a",
    });
  });

  it("returns false when the bridge throws", async () => {
    setElectron(true);
    electronNotify.mockRejectedValueOnce(new Error("ipc down"));
    await expect(nativeNotify({ title: "t" })).resolves.toBe(false);
  });
});

describe("onNativeNotificationActivated", () => {
  it("returns a no-op unsubscribe outside the shell", () => {
    setElectron(false);
    const cb = vi.fn();
    const unsubscribe = onNativeNotificationActivated(cb);
    // No bridge -> nothing subscribed, and the returned unsubscribe is safe.
    expect(electronOnNotificationActivated).not.toHaveBeenCalled();
    expect(() => unsubscribe()).not.toThrow();
  });

  it("returns a no-op unsubscribe under a shell lacking click routing", () => {
    setElectron(true, false);
    const cb = vi.fn();
    const unsubscribe = onNativeNotificationActivated(cb);
    expect(electronOnNotificationActivated).not.toHaveBeenCalled();
    expect(() => unsubscribe()).not.toThrow();
  });

  it("subscribes through the bridge and returns its unsubscribe", () => {
    setElectron(true);
    const cb = vi.fn();
    const unsubscribe = onNativeNotificationActivated(cb);
    expect(electronOnNotificationActivated).toHaveBeenCalledWith(cb);
    unsubscribe();
    expect(electronUnsubscribe).toHaveBeenCalledOnce();
  });

  it("subscribes through the iOS bridge and returns its unsubscribe", () => {
    setIOS(true);
    const cb = vi.fn();
    const unsubscribe = onNativeNotificationActivated(cb);
    expect(iosOnNotificationActivated).toHaveBeenCalledWith(cb);
    unsubscribe();
    expect(iosUnsubscribe).toHaveBeenCalledOnce();
  });

  it("returns a no-op unsubscribe when the bridge throws", () => {
    setElectron(true);
    electronOnNotificationActivated.mockImplementationOnce(() => {
      throw new Error("ipc down");
    });
    const unsubscribe = onNativeNotificationActivated(vi.fn());
    expect(() => unsubscribe()).not.toThrow();
  });
});

describe("onNativeSidebarDrag", () => {
  it("returns a no-op unsubscribe outside any native shell", () => {
    setIOS(false);
    const cb = vi.fn();
    const unsubscribe = onNativeSidebarDrag(cb);
    expect(iosOnSidebarDrag).not.toHaveBeenCalled();
    expect(() => unsubscribe()).not.toThrow();
  });

  it("subscribes through the iOS bridge and returns its unsubscribe", () => {
    setIOS(true);
    const cb = vi.fn();
    const unsubscribe = onNativeSidebarDrag(cb);
    expect(iosOnSidebarDrag).toHaveBeenCalledWith(cb);
    unsubscribe();
    expect(iosOnSidebarDragUnsubscribe).toHaveBeenCalledOnce();
  });

  it("returns a no-op unsubscribe under a shell lacking the gesture hook", () => {
    setIOS(true);
    delete (window as unknown as { omnigentNative: Record<string, unknown> }).omnigentNative
      .onSidebarDrag;
    const unsubscribe = onNativeSidebarDrag(vi.fn());
    expect(iosOnSidebarDrag).not.toHaveBeenCalled();
    expect(() => unsubscribe()).not.toThrow();
  });

  it("returns a no-op unsubscribe when the bridge throws", () => {
    setIOS(true);
    iosOnSidebarDrag.mockImplementationOnce(() => {
      throw new Error("bridge down");
    });
    const unsubscribe = onNativeSidebarDrag(vi.fn());
    expect(() => unsubscribe()).not.toThrow();
  });
});

describe("setBadgeCount", () => {
  it("is a no-op outside the shell", async () => {
    setElectron(false);
    await bridgeSetBadge(3);
    expect(electronSetBadge).not.toHaveBeenCalled();
  });

  it("routes the count through the Electron bridge", async () => {
    setElectron(true);
    await bridgeSetBadge(5);
    expect(electronSetBadge).toHaveBeenCalledWith(5);
  });

  it("routes the count through the iOS bridge", async () => {
    setIOS(true);
    await bridgeSetBadge(5);
    expect(iosSetBadge).toHaveBeenCalledWith(5);
    expect(electronSetBadge).not.toHaveBeenCalled();
  });

  it("routes the count through the Android bridge", async () => {
    setAndroid(true);
    await bridgeSetBadge(5);
    expect(androidSetBadge).toHaveBeenCalledWith(5);
    expect(electronSetBadge).not.toHaveBeenCalled();
  });

  it("forwards badge activation (tap target + text) to the Android bridge", async () => {
    setAndroid(true);
    const activation = { navigatePath: "/inbox", body: "2 sessions need your attention" };
    await bridgeSetBadge(2, activation);
    expect(androidSetBadge).toHaveBeenCalledWith(2, activation);
  });

  it("omits the activation arg when none is given (single-arg call preserved)", async () => {
    setAndroid(true);
    await bridgeSetBadge(3);
    // Older shells expect the bare-count signature — no trailing undefined.
    expect(androidSetBadge).toHaveBeenCalledWith(3);
  });

  it("forwards a zero count (the bridge clears the badge for <= 0)", async () => {
    setElectron(true);
    await bridgeSetBadge(0);
    expect(electronSetBadge).toHaveBeenCalledWith(0);
  });

  it("does not throw when the bridge setter throws", async () => {
    setElectron(true);
    electronSetBadge.mockImplementationOnce(() => {
      throw new Error("ipc down");
    });
    await expect(bridgeSetBadge(2)).resolves.toBeUndefined();
  });
});

describe("setNativeServerSwitcherHidden", () => {
  it("is a no-op outside the shell", () => {
    setNativeServerSwitcherHidden(true);
    expect(iosSetServerSwitcherHidden).not.toHaveBeenCalled();
  });

  it("routes switcher visibility through the iOS bridge", () => {
    setIOS(true);
    setNativeServerSwitcherHidden(true);
    setNativeServerSwitcherHidden(false);
    expect(iosSetServerSwitcherHidden).toHaveBeenNthCalledWith(1, true);
    expect(iosSetServerSwitcherHidden).toHaveBeenNthCalledWith(2, false);
    expect(iosSetSidebarOpen).not.toHaveBeenCalled();
  });

  it("falls back to the legacy sidebar bridge name", () => {
    setIOS(true);
    delete (window as unknown as { omnigentNative: Record<string, unknown> }).omnigentNative
      .setServerSwitcherHidden;
    setNativeServerSwitcherHidden(true);
    expect(iosSetSidebarOpen).toHaveBeenCalledWith(true);
  });

  it("does not throw when the bridge setter throws", () => {
    setIOS(true);
    iosSetServerSwitcherHidden.mockImplementationOnce(() => {
      throw new Error("bridge down");
    });
    expect(() => setNativeServerSwitcherHidden(true)).not.toThrow();
  });
});

describe("supportsNativeServerPicker", () => {
  it("is false in a plain browser", () => {
    expect(supportsNativeServerPicker()).toBe(false);
  });

  it("is false on an iOS shell without the picker bridge (floating-pill era)", () => {
    setIOS(true);
    expect(supportsNativeServerPicker()).toBe(false);
  });

  it("is true on an iOS shell exposing the picker bridge", () => {
    setIOS(true, true, true);
    expect(supportsNativeServerPicker()).toBe(true);
  });

  it("is false when a version-skewed shell exposes only part of the trio", () => {
    setIOS(true, true, true);
    delete (window as unknown as { omnigentNative: Record<string, unknown> }).omnigentNative
      .openServerSetup;
    expect(supportsNativeServerPicker()).toBe(false);
  });
});

describe("getServerPicker / switchServer over the iOS bridge", () => {
  it("resolves the iOS shell's picker payload", async () => {
    setIOS(true, true, true);
    const info = {
      currentOrigin: "https://ios.example.test",
      managedServers: [],
      recentServers: ["https://ios.example.test/", "https://other.example.test/"],
    };
    iosGetServerPicker.mockResolvedValue(info);

    await expect(getServerPicker()).resolves.toEqual(info);
    expect(iosGetServerPicker).toHaveBeenCalledWith({ rendersShellActions: true });
  });

  it("resolves null on an iOS shell without the picker bridge", async () => {
    setIOS(true);
    await expect(getServerPicker()).resolves.toBeNull();
    expect(iosGetServerPicker).not.toHaveBeenCalled();
  });

  it("routes a switch request through the iOS bridge", async () => {
    setIOS(true, true, true);
    await switchServer("https://other.example.test/");
    expect(iosSwitchServer).toHaveBeenCalledWith("https://other.example.test/");
  });

  it("resolves null when the iOS picker bridge rejects", async () => {
    setIOS(true, true, true);
    iosGetServerPicker.mockRejectedValueOnce(new Error("bridge down"));
    await expect(getServerPicker()).resolves.toBeNull();
  });
});

describe("runAuthDebugAction", () => {
  const nativeApi = () =>
    (window as unknown as { omnigentNative: Record<string, unknown> }).omnigentNative;

  it("does nothing on a shell without the method", () => {
    setAndroid(true);
    expect(() => runAuthDebugAction(20101)).not.toThrow();
  });

  it("passes the fault id to the shell", () => {
    setAndroid(true);
    const run = vi.fn();
    nativeApi().runAuthDebugAction = run;
    runAuthDebugAction(20101);
    expect(run).toHaveBeenCalledWith(20101);
  });

  it("swallows a throwing shell", () => {
    setAndroid(true);
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    nativeApi().runAuthDebugAction = () => {
      throw new Error("bridge down");
    };
    expect(() => runAuthDebugAction(20101)).not.toThrow();
    expect(warn).toHaveBeenCalled();
    warn.mockRestore();
  });
});

describe("desktop command bridge", () => {
  type CommandListener = (event: {
    command: string;
    browserViewId: string | null;
    closingQuits?: boolean;
    quitDetail?: string | null;
  }) => void;

  function installDesktop(api: Record<string, unknown>): void {
    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      setBadgeCount: () => {},
      notify: async () => false,
      ...api,
    };
  }

  afterEach(() => {
    delete (window as unknown as Record<string, unknown>).omnigentDesktop;
  });

  it("needs both the subscription and the state report", () => {
    expect(supportsDesktopCommands()).toBe(false);
    installDesktop({ onDesktopCommand: () => () => {} });
    expect(supportsDesktopCommands()).toBe(false);
    installDesktop({ onDesktopCommand: () => () => {}, setDesktopCommandState: () => {} });
    expect(supportsDesktopCommands()).toBe(true);
  });

  it("routes commands only where the shell lists every one of them", () => {
    const bridge = { onDesktopCommand: () => () => {}, setDesktopCommandState: () => {} };
    // No shell, or a shell from before the command bridge.
    expect(shellRoutesDesktopCommands(["go-back"])).toBe(false);
    installDesktop({ desktopCommands: ["go-back", "go-forward"] });
    expect(shellRoutesDesktopCommands(["go-back"])).toBe(false);
    // A bridge from before the list, a malformed list, then a list missing one of them.
    installDesktop(bridge);
    expect(shellRoutesDesktopCommands(["go-back"])).toBe(false);
    installDesktop({ ...bridge, desktopCommands: "go-back" });
    expect(shellRoutesDesktopCommands(["go-back"])).toBe(false);
    installDesktop({ ...bridge, desktopCommands: ["close", "go-back"] });
    expect(shellRoutesDesktopCommands(["go-back", "go-forward"])).toBe(false);
    // A shell that lists them all.
    installDesktop({ ...bridge, desktopCommands: ["close", "go-back", "go-forward"] });
    expect(shellRoutesDesktopCommands(["go-back", "go-forward"])).toBe(true);
  });

  it("forwards known commands and drops ones this page doesn't know", () => {
    let listener: CommandListener = () => {};
    const unsubscribe = vi.fn();
    installDesktop({
      onDesktopCommand: (callback: CommandListener) => {
        listener = callback;
        return unsubscribe;
      },
    });
    const received = vi.fn();
    const stop = onDesktopCommand(received);

    listener({ command: "close", browserViewId: "browser-tab:s:t", closingQuits: true });
    listener({ command: "open-everything", browserViewId: null });
    listener({ command: "new-terminal", browserViewId: null });
    listener({ command: "quit", browserViewId: null, quitDetail: "The local server will stop." });
    expect(received.mock.calls).toEqual([
      [
        {
          command: "close",
          browserViewId: "browser-tab:s:t",
          closingQuits: true,
          quitDetail: null,
        },
      ],
      [{ command: "new-terminal", browserViewId: null, closingQuits: false, quitDetail: null }],
      [
        {
          command: "quit",
          browserViewId: null,
          closingQuits: false,
          quitDetail: "The local server will stop.",
        },
      ],
    ]);
    stop();
    expect(unsubscribe).toHaveBeenCalled();
  });

  it("degrades to no-ops outside a supporting shell", async () => {
    expect(onDesktopCommand(() => {})).toBeTypeOf("function");
    expect(() =>
      setDesktopCommandState({ commands: [], sessionPinned: false, sessionArchived: false }),
    ).not.toThrow();
    await expect(closeDesktopWindow()).resolves.toBe(false);
    await expect(confirmDesktopQuit(false)).resolves.toBe(false);
  });

  it("reports the conversation on screen to a shell that listens for it", () => {
    // An older shell has no such method: the report is simply dropped.
    installDesktop({});
    expect(() => reportConversationShown("conv_a")).not.toThrow();

    const report = vi.fn();
    installDesktop({ reportConversationShown: report });
    reportConversationShown("conv_a");
    reportConversationShown(null);
    expect(report.mock.calls).toEqual([["conv_a"], [null]]);

    report.mockImplementationOnce(() => {
      throw new Error("bridge down");
    });
    expect(() => reportConversationShown("conv_a")).not.toThrow();
  });

  it("confirms a quit with the Don't ask again choice", async () => {
    const confirmQuit = vi.fn().mockResolvedValue(true);
    installDesktop({ confirmQuit });
    await expect(confirmDesktopQuit(true)).resolves.toBe(true);
    expect(confirmQuit).toHaveBeenCalledWith({ dontAskAgain: true });

    confirmQuit.mockRejectedValueOnce(new Error("bridge down"));
    await expect(confirmDesktopQuit(false)).resolves.toBe(false);
  });

  it("reports state and asks the shell to close the window", async () => {
    const setState = vi.fn();
    const closeWindow = vi.fn().mockResolvedValue(true);
    installDesktop({ setDesktopCommandState: setState, closeWindow });
    const state = { commands: ["close" as const], sessionPinned: true, sessionArchived: false };

    setDesktopCommandState(state);
    expect(setState).toHaveBeenCalledWith(state);
    await expect(closeDesktopWindow()).resolves.toBe(true);

    closeWindow.mockRejectedValueOnce(new Error("bridge down"));
    await expect(closeDesktopWindow()).resolves.toBe(false);
  });
});

describe("system dictation bridge", () => {
  afterEach(() => {
    delete (window as unknown as Record<string, unknown>).omnigentDesktop;
  });

  it("is unsupported outside a shell that exposes it", async () => {
    expect(supportsSystemDictation()).toBe(false);
    await expect(startSystemDictation()).resolves.toBe(false);

    (window as unknown as Record<string, unknown>).omnigentDesktop = { kind: "electron" };
    expect(supportsSystemDictation()).toBe(false);
  });

  it("resolves whether the shell started macOS Dictation", async () => {
    const start = vi.fn().mockResolvedValue(true);
    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      startSystemDictation: start,
    };
    expect(supportsSystemDictation()).toBe(true);
    await expect(startSystemDictation()).resolves.toBe(true);

    start.mockResolvedValueOnce(false);
    await expect(startSystemDictation()).resolves.toBe(false);

    // A rejected IPC call reads as not started, so the mic can report it.
    start.mockRejectedValueOnce(new Error("ipc down"));
    await expect(startSystemDictation()).resolves.toBe(false);
  });
});

describe("right sidebar window bridge", () => {
  afterEach(() => {
    delete (window as unknown as Record<string, unknown>).omnigentDesktop;
  });

  function installRightSidebarWindow(overrides: Record<string, unknown> = {}) {
    const bridge = {
      getWidensWindow: vi.fn().mockResolvedValue(true),
      setWidensWindow: vi.fn().mockResolvedValue(true),
      opened: vi.fn(),
      closed: vi.fn(),
      ...overrides,
    };
    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      rightSidebarWindow: bridge,
    };
    return bridge;
  }

  it("is unsupported in a browser and on shells without the whole bridge", async () => {
    expect(supportsWidenWindowForRightSidebar()).toBe(false);
    await expect(getWidenWindowForRightSidebar()).resolves.toBeNull();
    await expect(setWidenWindowForRightSidebar(true)).resolves.toBe(false);
    expect(() => reportRightSidebarVisibility(true, 420)).not.toThrow();

    (window as unknown as Record<string, unknown>).omnigentDesktop = { kind: "electron" };
    expect(supportsWidenWindowForRightSidebar()).toBe(false);

    const partial = installRightSidebarWindow({ closed: undefined });
    expect(supportsWidenWindowForRightSidebar()).toBe(false);
    reportRightSidebarVisibility(true, 420);
    expect(partial.opened).not.toHaveBeenCalled();
  });

  it("reads and saves the setting, reading a failed call as unknown or unsaved", async () => {
    const bridge = installRightSidebarWindow();
    expect(supportsWidenWindowForRightSidebar()).toBe(true);
    await expect(getWidenWindowForRightSidebar()).resolves.toBe(true);
    await expect(setWidenWindowForRightSidebar(false)).resolves.toBe(true);
    expect(bridge.setWidensWindow).toHaveBeenCalledWith(false);

    bridge.getWidensWindow.mockRejectedValueOnce(new Error("ipc down"));
    await expect(getWidenWindowForRightSidebar()).resolves.toBeNull();
    bridge.setWidensWindow.mockResolvedValueOnce(false);
    await expect(setWidenWindowForRightSidebar(true)).resolves.toBe(false);
    bridge.setWidensWindow.mockRejectedValueOnce(new Error("ipc down"));
    await expect(setWidenWindowForRightSidebar(true)).resolves.toBe(false);
  });

  it("reports the sidebar opening with its width, and closing", () => {
    const bridge = installRightSidebarWindow();
    reportRightSidebarVisibility(true, 420);
    expect(bridge.opened).toHaveBeenCalledWith(420);
    reportRightSidebarVisibility(false, 420);
    expect(bridge.closed).toHaveBeenCalledTimes(1);
  });

  it("resets growth tracking when supported and tolerates older shells and failed IPC", () => {
    expect(() => resetRightSidebarWindowTracking()).not.toThrow();
    installRightSidebarWindow();
    expect(supportsWidenWindowForRightSidebar()).toBe(true);
    expect(() => resetRightSidebarWindowTracking()).not.toThrow();

    const reset = vi.fn();
    installRightSidebarWindow({ reset });
    resetRightSidebarWindowTracking();
    expect(reset).toHaveBeenCalledOnce();

    reset.mockImplementation(() => {
      throw new Error("ipc down");
    });
    expect(() => resetRightSidebarWindowTracking()).not.toThrow();
  });
});

describe("desktop session windows", () => {
  function setSessionWindowBridge(openSessionWindow?: (id: string) => Promise<boolean>): void {
    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      ...(openSessionWindow ? { openSessionWindow } : {}),
    };
  }

  it("asks a capable shell to open the session and reports its answer", async () => {
    const openSessionWindow = vi.fn().mockResolvedValue(true);
    setSessionWindowBridge(openSessionWindow);

    expect(supportsDesktopSessionWindows()).toBe(true);
    expect(await openDesktopSessionWindow("conv_1")).toBe(true);
    expect(openSessionWindow).toHaveBeenCalledWith("conv_1");
  });

  it("reports no window for an older shell, a browser, or a failed request", async () => {
    setSessionWindowBridge();
    expect(supportsDesktopSessionWindows()).toBe(false);
    expect(await openDesktopSessionWindow("conv_1")).toBe(false);

    setElectron(false);
    expect(supportsDesktopSessionWindows()).toBe(false);
    expect(await openDesktopSessionWindow("conv_1")).toBe(false);

    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      setSessionWindowBridge(() => Promise.reject(new Error("ipc down")));
      expect(await openDesktopSessionWindow("conv_1")).toBe(false);
      expect(warn).toHaveBeenCalled();
      setSessionWindowBridge(() => Promise.resolve(false));
      expect(await openDesktopSessionWindow("conv_1")).toBe(false);
    } finally {
      warn.mockRestore();
    }
  });
});
