import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { FLOATING_COMPOSER_SHORTCUT_ENTRY } from "./catalog/general";
import type { SettingsAvailability } from "./catalog/types";
import { useSettingsAvailability } from "./useSettingsAvailability";

vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => false }));

afterEach(() => {
  cleanup();
  delete (window as unknown as Record<string, unknown>).omnigentDesktop;
});

/** A desktop shell with the shortcut calls, answering whether it takes the panel's id. */
function renderAvailability(
  flag: boolean,
  floatingComposerShortcut: boolean,
  getNotificationSettings?: () => Promise<unknown>,
) {
  const getDesktopFeatures = vi.fn().mockResolvedValue({ floatingComposerShortcut });
  (window as unknown as Record<string, unknown>).omnigentDesktop = {
    kind: "electron",
    getGlobalShortcut: vi.fn(),
    setGlobalShortcut: vi.fn(),
    getDesktopFeatures,
    getNotificationSettings,
  };
  const info: ServerInfo = {
    ...FALLBACK_SERVER_INFO,
    features: { ...FALLBACK_SERVER_INFO.features, floating_composer: flag },
  };
  const wrapper = ({ children }: PropsWithChildren) => (
    <CapabilitiesProvider info={info}>{children}</CapabilitiesProvider>
  );
  return { getDesktopFeatures, ...renderHook(() => useSettingsAvailability(), { wrapper }) };
}

it("offers notification search results only after the shell returns settings", async () => {
  const { result } = renderAvailability(false, false, async () => ({
    mode: "always",
    soundEnabled: false,
    soundName: "Glass",
    sounds: ["Glass"],
  }));
  expect(result.current.notificationSettings).toBe(false);
  await waitFor(() => expect(result.current.notificationSettings).toBe(true));
});

it("offers Codex hook review search results only with explicit server support and updates live", () => {
  let info: ServerInfo | "loading" = "loading";
  const wrapper = ({ children }: PropsWithChildren) => (
    <CapabilitiesProvider info={info}>{children}</CapabilitiesProvider>
  );
  const { result, rerender } = renderHook(() => useSettingsAvailability(), { wrapper });
  expect(result.current.codexAutoApproveHooks).toBe(false);
  for (const supported of [undefined, false, true, false]) {
    info = { ...FALLBACK_SERVER_INFO, codex_auto_approve_hooks: supported };
    rerender();
    expect(result.current.codexAutoApproveHooks).toBe(supported === true);
  }
});

it("leaves notification search results out when an older shell has no settings", async () => {
  const { result } = renderAvailability(false, false);
  await act(async () => {});
  expect(result.current.notificationSettings).toBe(false);
});

const listsNewAgentRow = (availability: SettingsAvailability) =>
  FLOATING_COMPOSER_SHORTCUT_ENTRY.available?.(availability) === true;

it("lists the New Agent row once a shell that takes its id answers, with floating_composer on", async () => {
  const { result, getDesktopFeatures } = renderAvailability(true, true);

  // Until the shell answers, search leaves the row out, as the page does.
  expect(listsNewAgentRow(result.current)).toBe(false);
  await waitFor(() => expect(listsNewAgentRow(result.current)).toBe(true));
  expect(getDesktopFeatures).toHaveBeenCalledOnce();
});

it("leaves the New Agent row out on a shell that would save the show shortcut instead", async () => {
  const { result, getDesktopFeatures } = renderAvailability(true, false);

  await waitFor(() => expect(getDesktopFeatures).toHaveBeenCalled());
  await act(async () => {});

  expect(listsNewAgentRow(result.current)).toBe(false);
  expect(result.current.globalShortcut).toBe(true);
});

it("leaves the New Agent row out, without asking the shell, while floating_composer is off", async () => {
  const { result, getDesktopFeatures } = renderAvailability(false, true);
  await act(async () => {});

  expect(listsNewAgentRow(result.current)).toBe(false);
  expect(getDesktopFeatures).not.toHaveBeenCalled();
});
