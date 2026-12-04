import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getNotificationPermission } from "@/lib/browserNotifications";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { getOttoNotificationPrefs, saveOttoNotificationPrefs } from "./ottoApi";
import { DEFAULT_OTTO_NOTIFICATION_PREFS, deviceTimeZone } from "./ottoNotifications";
import { OTTO_ALERTS_BLOCKED, OttoNotificationsGroup } from "./OttoNotificationSettings";
import { renderWithOtto } from "./testUtils";
import type * as BrowserNotificationsModule from "@/lib/browserNotifications";
import type * as OttoApiModule from "./ottoApi";

vi.mock("./ottoApi", async (importOriginal) => ({
  ...(await importOriginal<typeof OttoApiModule>()),
  getOttoNotificationPrefs: vi.fn(),
  saveOttoNotificationPrefs: vi.fn(),
}));
vi.mock("@/lib/browserNotifications", async (importOriginal) => ({
  ...(await importOriginal<typeof BrowserNotificationsModule>()),
  getNotificationPermission: vi.fn(() => "granted"),
}));

beforeEach(() => {
  vi.mocked(getOttoNotificationPrefs).mockResolvedValue(DEFAULT_OTTO_NOTIFICATION_PREFS);
  vi.mocked(saveOttoNotificationPrefs).mockImplementation(async (prefs) => prefs);
});

afterEach(() => vi.clearAllMocks());

describe("Otto's notification settings", () => {
  it("saves a change to the person's preferences", async () => {
    renderWithOtto(<OttoNotificationsGroup />);
    const sound = await screen.findByRole("switch", {
      name: "Play a sound for Otto's notifications",
    });
    expect(sound).not.toBeChecked();
    fireEvent.click(sound);
    await waitFor(() =>
      expect(saveOttoNotificationPrefs).toHaveBeenCalledWith(
        {
          ...DEFAULT_OTTO_NOTIFICATION_PREFS,
          sound: true,
          quietHours: { ...DEFAULT_OTTO_NOTIFICATION_PREFS.quietHours, timezone: deviceTimeZone() },
        },
        expect.anything(),
      ),
    );

    const quiet = screen.getByRole("switch", { name: "Quiet hours for Otto" });
    expect(quiet).toBeChecked();
    expect(screen.getByRole("combobox", { name: "Working hours start" })).toHaveTextContent(
      "09:00",
    );
    expect(screen.getByRole("combobox", { name: "Working hours end" })).toHaveTextContent("18:00");
  });

  it("disables the hours while quiet hours are off", async () => {
    vi.mocked(getOttoNotificationPrefs).mockResolvedValue({
      ...DEFAULT_OTTO_NOTIFICATION_PREFS,
      quietHours: { enabled: false, startHour: 8, endHour: 17, timezone: "Europe/London" },
    });
    renderWithOtto(<OttoNotificationsGroup />);
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Working hours start" })).toHaveTextContent(
        "08:00",
      ),
    );
    expect(screen.getByRole("combobox", { name: "Working hours start" })).toBeDisabled();
    expect(screen.getByTestId("otto-quiet-hours-zone")).toHaveTextContent(
      "Times are in Europe/London.",
    );
  });

  it("says when the browser blocks Otto's alerts", async () => {
    vi.mocked(getNotificationPermission).mockReturnValue("denied");
    renderWithOtto(<OttoNotificationsGroup />);
    expect(await screen.findByTestId("otto-alerts-blocked")).toHaveTextContent(OTTO_ALERTS_BLOCKED);
  });

  it("shows nothing until the server offers Otto", () => {
    renderWithOtto(<OttoNotificationsGroup />, { info: SERVER_INFO_OFFLINE_FALLBACK });
    expect(screen.queryByText("Otto")).toBeNull();
  });
});
