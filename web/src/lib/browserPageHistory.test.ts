import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  forgetBrowserPageHistory,
  publishBrowserPageHistory,
  readBrowserPageHistory,
  resetBrowserPageHistoryForTests,
  stepBrowserPageHistory,
  useBrowserPageHistory,
} from "./browserPageHistory";
import { stepBrowserPage, supportsBrowserPageSteps } from "./nativeBridge";

const VIEW = "browser-tab:conv_pages:one";

function installShell(overrides: Record<string, unknown> = {}) {
  const shell = {
    kind: "electron",
    browserOpenOrNavigate: vi.fn(),
    browserGoBack: vi.fn().mockResolvedValue({ ok: true, canGoBack: false, canGoForward: true }),
    browserGoForward: vi.fn().mockResolvedValue({ ok: true, canGoBack: true, canGoForward: false }),
    onBrowserNavState: vi.fn(() => () => {}),
    ...overrides,
  };
  (window as unknown as Record<string, unknown>).omnigentDesktop = shell;
  return shell;
}

afterEach(() => {
  resetBrowserPageHistoryForTests();
  delete (window as unknown as Record<string, unknown>).omnigentDesktop;
});

describe("supportsBrowserPageSteps", () => {
  it("needs the browser, both step calls and the back/forward events", () => {
    installShell();
    expect(supportsBrowserPageSteps()).toBe(true);
  });

  it.each([
    ["back/forward events", { onBrowserNavState: undefined }],
    ["Go back", { browserGoBack: undefined }],
    ["Go forward", { browserGoForward: undefined }],
    ["embedded browser", { browserOpenOrNavigate: undefined }],
  ])("is false on a shell without %s", (_missing, overrides) => {
    installShell(overrides);
    expect(supportsBrowserPageSteps()).toBe(false);
  });

  it("is false outside the desktop shell", () => {
    expect(supportsBrowserPageSteps()).toBe(false);
  });
});

describe("stepBrowserPage", () => {
  it("calls the shell's own step for the view", async () => {
    const shell = installShell();
    await expect(stepBrowserPage(VIEW, "back")).resolves.toEqual({
      ok: true,
      canGoBack: false,
      canGoForward: true,
    });
    expect(shell.browserGoBack).toHaveBeenCalledWith(VIEW);
    expect(shell.browserGoForward).not.toHaveBeenCalled();
  });

  it("resolves null, calling nothing, on an older shell", async () => {
    const shell = installShell({ onBrowserNavState: undefined });
    await expect(stepBrowserPage(VIEW, "back")).resolves.toBeNull();
    expect(shell.browserGoBack).not.toHaveBeenCalled();
  });

  it("resolves null when the shell's step throws", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    installShell({ browserGoBack: vi.fn().mockRejectedValue(new Error("gone")) });
    await expect(stepBrowserPage(VIEW, "back")).resolves.toBeNull();
  });
});

describe("browser page history", () => {
  it("keeps what the shell last reported for a view until it's forgotten", () => {
    const { result } = renderHook(() => useBrowserPageHistory(VIEW));
    expect(result.current).toBeUndefined();
    act(() => publishBrowserPageHistory(VIEW, { canGoBack: true, canGoForward: false }));
    expect(result.current).toEqual({ canGoBack: true, canGoForward: false });
    act(() => forgetBrowserPageHistory(VIEW));
    expect(result.current).toBeUndefined();
  });

  it("records where a step leaves the page", async () => {
    installShell();
    publishBrowserPageHistory(VIEW, { canGoBack: true, canGoForward: false });
    await expect(stepBrowserPageHistory(VIEW, "back")).resolves.toBe(true);
    expect(readBrowserPageHistory(VIEW)).toEqual({ canGoBack: false, canGoForward: true });
  });

  it("leaves the record alone when a step fails", async () => {
    installShell({ browserGoBack: vi.fn().mockResolvedValue({ ok: false }) });
    publishBrowserPageHistory(VIEW, { canGoBack: true, canGoForward: false });
    await expect(stepBrowserPageHistory(VIEW, "back")).resolves.toBe(false);
    expect(readBrowserPageHistory(VIEW)).toEqual({ canGoBack: true, canGoForward: false });
  });
});
