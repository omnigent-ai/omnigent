// Guards notification settings through real nativeBridge wrappers and a fake Electron preload/IPC boundary.
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import type {
  NativeNotificationSettings,
  NativeNotificationSettingsPatch,
} from "@/lib/nativeBridge";
import { SettingsNotificationsSection } from "./SettingsNotificationsSection";

const defaults: NativeNotificationSettings = {
  mode: "when-away",
  soundEnabled: false,
  soundName: "Glass",
  sounds: ["Glass", "Ping"],
};

let settings: NativeNotificationSettings;
let modeChanged: ((mode: "when-away" | "always") => void) | undefined;
let rejectSave = false;
const ipcInvoke = vi.fn<(channel: string, ...args: unknown[]) => Promise<unknown>>();

function installNotificationPreload(): void {
  Object.assign(window, {
    omnigentDesktop: {
      kind: "electron",
      getNotificationSettings: () => ipcInvoke("omnigent:get-notification-settings"),
      setNotificationSettings: (patch: NativeNotificationSettingsPatch) =>
        ipcInvoke("omnigent:set-notification-settings", patch),
      previewNotificationSound: (name: string) =>
        ipcInvoke("omnigent:preview-notification-sound", name),
      openNotificationSettings: () => ipcInvoke("omnigent:open-notification-settings"),
      notify: (params: unknown) => ipcInvoke("omnigent:notify", params),
      onNotificationModeChanged: (callback: (mode: "when-away" | "always") => void) => {
        modeChanged = callback;
        return () => {
          if (modeChanged === callback) modeChanged = undefined;
        };
      },
    },
  });
}

beforeEach(() => {
  settings = { ...defaults, sounds: [...defaults.sounds] };
  modeChanged = undefined;
  rejectSave = false;
  ipcInvoke.mockReset();
  ipcInvoke.mockImplementation(async (channel, input) => {
    switch (channel) {
      case "omnigent:get-notification-settings":
        return { ...settings, sounds: [...settings.sounds] };
      case "omnigent:set-notification-settings":
        if (rejectSave) throw new Error("IPC failed");
        if (!input || typeof input !== "object" || Array.isArray(input)) {
          throw new Error("invalid test IPC patch");
        }
        settings = { ...settings, ...input };
        return { ...settings, sounds: [...settings.sounds] };
      case "omnigent:notify":
        return true;
      default:
        return undefined;
    }
  });
  installNotificationPreload();
});

afterEach(() => {
  cleanup();
  Reflect.deleteProperty(window, "omnigentDesktop");
});

it("loads saved controls, saves Always, and refreshes changes from another window", async () => {
  render(<SettingsNotificationsSection />, { wrapper: MemoryRouter });
  const always = await screen.findByRole("radio", { name: /Always/ });
  expect(always).not.toBeChecked();
  fireEvent.click(always);
  await waitFor(() => expect(always).toBeChecked());
  expect(ipcInvoke).toHaveBeenCalledWith("omnigent:set-notification-settings", { mode: "always" });

  settings = { ...settings, mode: "when-away" };
  await act(async () => modeChanged?.("when-away"));
  expect(always).not.toBeChecked();
});

it("selects and previews a sound while sound is off, then enables sound", async () => {
  const user = userEvent.setup();
  render(<SettingsNotificationsSection />, { wrapper: MemoryRouter });
  const toggle = await screen.findByRole("switch", { name: "Play notification sound" });
  expect(toggle).not.toBeChecked();

  await user.click(screen.getByRole("combobox", { name: "Notification sound" }));
  await user.click(screen.getByRole("option", { name: "Ping" }));
  await waitFor(() =>
    expect(ipcInvoke).toHaveBeenCalledWith("omnigent:set-notification-settings", {
      soundName: "Ping",
    }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Preview sound" }));
  await waitFor(() =>
    expect(ipcInvoke).toHaveBeenCalledWith("omnigent:preview-notification-sound", "Ping"),
  );
  fireEvent.click(toggle);
  await waitFor(() => expect(toggle).toBeChecked());
  expect(ipcInvoke).toHaveBeenCalledWith("omnigent:set-notification-settings", {
    soundEnabled: true,
  });
});

it("sends a test notification and opens system settings", async () => {
  render(<SettingsNotificationsSection />, { wrapper: MemoryRouter });
  await screen.findByRole("radio", { name: /Always/ });
  fireEvent.click(screen.getByRole("button", { name: "Send test notification" }));
  expect(await screen.findByRole("status")).toHaveTextContent("Test sent");
  expect(ipcInvoke).toHaveBeenCalledWith(
    "omnigent:notify",
    expect.objectContaining({ navigatePath: "/settings/notifications" }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Open macOS notification settings" }));
  await waitFor(() =>
    expect(ipcInvoke).toHaveBeenCalledWith("omnigent:open-notification-settings"),
  );
});

it("keeps the saved selection and reports a failed native save", async () => {
  rejectSave = true;
  render(<SettingsNotificationsSection />, { wrapper: MemoryRouter });
  const always = await screen.findByRole("radio", { name: /Always/ });
  fireEvent.click(always);
  expect(await screen.findByRole("alert")).toHaveTextContent("Please try again");
  expect(always).not.toBeChecked();
});

it("explains an older shell without showing working-looking controls", async () => {
  Object.assign(window, { omnigentDesktop: { kind: "electron" } });
  render(<SettingsNotificationsSection />, { wrapper: MemoryRouter });
  expect(await screen.findByText(/up-to-date Omnigent desktop app/)).toBeInTheDocument();
  expect(screen.queryByRole("radio")).not.toBeInTheDocument();
});
