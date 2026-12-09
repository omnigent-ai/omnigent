import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getNotificationPermission } from "@/lib/browserNotifications";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { getOttoNotificationPrefs, saveOttoNotificationPrefs } from "./ottoApi";
import {
  DEFAULT_OTTO_NOTIFICATION_PREFS,
  applyNotificationPrefsPatch,
  deviceTimeZone,
} from "./ottoNotifications";
import { OTTO_ALERTS_BLOCKED, OttoNotificationsGroup } from "./OttoNotificationSettings";
import { OTTO_QUERY_KEYS } from "./ottoQueries";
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
  vi.mocked(saveOttoNotificationPrefs).mockImplementation(async (patch) =>
    applyNotificationPrefsPatch(DEFAULT_OTTO_NOTIFICATION_PREFS, patch),
  );
});

afterEach(() => vi.clearAllMocks());

describe("Otto's notification settings", () => {
  it("saves a change, with this device's zone while none is saved", async () => {
    const { queryClient } = renderWithOtto(<OttoNotificationsGroup />);
    const sound = await screen.findByRole("switch", {
      name: "Play a sound for Otto's notifications",
    });
    expect(sound).not.toBeChecked();
    await waitFor(() =>
      expect(queryClient.getQueryData(OTTO_QUERY_KEYS.notificationPrefs)).toBeDefined(),
    );
    fireEvent.click(sound);
    await waitFor(() =>
      expect(saveOttoNotificationPrefs).toHaveBeenCalledWith(
        { sound: true, quietHours: { timezone: deviceTimeZone() } },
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

  it("shows a change at once and puts it back when saving fails", async () => {
    let failSave: (error: Error) => void = () => {};
    vi.mocked(saveOttoNotificationPrefs).mockImplementation(
      () =>
        new Promise((_resolve, reject) => {
          failSave = reject;
        }),
    );
    renderWithOtto(<OttoNotificationsGroup />);
    const sound = await screen.findByRole("switch", {
      name: "Play a sound for Otto's notifications",
    });
    fireEvent.click(sound);
    await waitFor(() => expect(sound).toBeChecked());
    failSave(new Error("500"));
    expect(await screen.findByText("Couldn't save that change. Try again.")).toBeInTheDocument();
    expect(sound).not.toBeChecked();
  });

  it("saves how often Otto suggests", async () => {
    const user = userEvent.setup();
    renderWithOtto(<OttoNotificationsGroup />);
    const frequency = await screen.findByRole("combobox", { name: "How often Otto suggests" });
    expect(frequency).toHaveTextContent("Normal (3 a day)");
    await user.click(frequency);
    await user.click(await screen.findByRole("option", { name: "Keep me posted (8 a day)" }));
    await waitFor(() =>
      expect(saveOttoNotificationPrefs).toHaveBeenCalledWith(
        { suggestions: "more", quietHours: { timezone: deviceTimeZone() } },
        expect.anything(),
      ),
    );
  });

  it("doesn't offer an end hour equal to the start", async () => {
    const user = userEvent.setup();
    renderWithOtto(<OttoNotificationsGroup />);
    await user.click(await screen.findByRole("combobox", { name: "Working hours end" }));
    expect(await screen.findByRole("option", { name: "09:00" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(screen.getByRole("option", { name: "10:00" })).not.toHaveAttribute(
      "aria-disabled",
      "true",
    );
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
    // The brief still reads the zone, so it stays editable.
    const zone = screen.getByRole("combobox", { name: "Time zone" });
    expect(zone).toHaveTextContent("Europe/London");
    expect(zone).toBeEnabled();
  });

  it("saves this device's zone when the person picks it on a fresh profile", async () => {
    const user = userEvent.setup();
    const device = deviceTimeZone().replaceAll("_", " ");
    renderWithOtto(<OttoNotificationsGroup />);
    const zone = await screen.findByRole("combobox", { name: "Time zone" });
    expect(zone).toHaveTextContent(device);
    expect(await screen.findByTestId("otto-timezone-note")).toHaveTextContent("Not saved yet");
    await user.click(zone);
    await user.click(await screen.findByRole("option", { name: device }));
    await waitFor(() =>
      expect(saveOttoNotificationPrefs).toHaveBeenCalledWith(
        { quietHours: { timezone: deviceTimeZone() } },
        expect.anything(),
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId("otto-timezone-note")).toHaveTextContent(
        "Your working hours and Otto's daily brief use this zone.",
      ),
    );
  });

  it("saves the zone the person picks", async () => {
    const user = userEvent.setup();
    vi.mocked(getOttoNotificationPrefs).mockResolvedValue({
      ...DEFAULT_OTTO_NOTIFICATION_PREFS,
      quietHours: { ...DEFAULT_OTTO_NOTIFICATION_PREFS.quietHours, timezone: "Europe/London" },
    });
    renderWithOtto(<OttoNotificationsGroup />);
    const zone = await screen.findByRole("combobox", { name: "Time zone" });
    await waitFor(() => expect(zone).toHaveTextContent("Europe/London"));
    await user.click(zone);
    await user.type(screen.getByRole("combobox", { name: "Search time zones" }), "new york");
    await user.click(await screen.findByRole("option", { name: "America/New York" }));
    await waitFor(() =>
      expect(saveOttoNotificationPrefs).toHaveBeenCalledWith(
        { quietHours: { timezone: "America/New_York" } },
        expect.anything(),
      ),
    );
    expect(zone).toHaveTextContent("America/New York");
  });

  it("keeps a saved zone when another setting changes", async () => {
    vi.mocked(getOttoNotificationPrefs).mockResolvedValue({
      ...DEFAULT_OTTO_NOTIFICATION_PREFS,
      quietHours: { ...DEFAULT_OTTO_NOTIFICATION_PREFS.quietHours, timezone: "Asia/Tokyo" },
    });
    renderWithOtto(<OttoNotificationsGroup />);
    const zone = await screen.findByRole("combobox", { name: "Time zone" });
    await waitFor(() => expect(zone).toHaveTextContent("Asia/Tokyo"));
    fireEvent.click(screen.getByRole("switch", { name: "Play a sound for Otto's notifications" }));
    fireEvent.click(screen.getByRole("switch", { name: "Quiet hours for Otto" }));
    await waitFor(() => expect(saveOttoNotificationPrefs).toHaveBeenCalledTimes(2));
    expect(vi.mocked(saveOttoNotificationPrefs).mock.calls.map(([patch]) => patch)).toEqual([
      { sound: true },
      { quietHours: { enabled: false } },
    ]);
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
