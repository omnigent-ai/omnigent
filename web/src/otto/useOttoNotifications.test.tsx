import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { showNotification } from "@/lib/browserNotifications";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { useAppWindowFocused } from "@/lib/windowFocus";
import {
  type NeedsYouItem,
  type OttoStatus,
  getOttoNotificationPrefs,
  getOttoStatus,
  listNeedsYou,
  openOtto,
  saveOttoNotificationPrefs,
} from "./ottoApi";
import { playOttoChime } from "./ottoChime";
import {
  DEFAULT_OTTO_NOTIFICATION_PREFS,
  EMPTY_SEEN_RECORD,
  type OttoNotificationPrefs,
  applyNotificationPrefsPatch,
  deviceTimeZone,
} from "./ottoNotifications";
import { OTTO_QUERY_KEYS } from "./ottoQueries";
import { VIEWING_STORAGE_KEY, resetSeenStoreForTests, writeSeenRecord } from "./ottoSeenStore";
import { OTTO_INFO } from "./testUtils";
import { useOttoNotifications } from "./useOttoNotifications";
import type * as OttoApiModule from "./ottoApi";
import type * as OttoNotificationsModule from "./ottoNotifications";

vi.mock("sonner", () => ({ toast: vi.fn() }));
vi.mock("@/lib/browserNotifications", () => ({ showNotification: vi.fn() }));
vi.mock("@/lib/windowFocus", () => ({ useAppWindowFocused: vi.fn(() => true) }));
vi.mock("./ottoChime", () => ({ playOttoChime: vi.fn() }));
vi.mock("./ottoApi", async (importOriginal) => ({
  ...(await importOriginal<typeof OttoApiModule>()),
  getOttoStatus: vi.fn(),
  openOtto: vi.fn(),
  listNeedsYou: vi.fn(),
  getOttoNotificationPrefs: vi.fn(),
  saveOttoNotificationPrefs: vi.fn(),
}));
vi.mock("./ottoNotifications", async (importOriginal) => ({
  ...(await importOriginal<typeof OttoNotificationsModule>()),
  deviceTimeZone: vi.fn(() => "UTC"),
}));

const STATUS: OttoStatus = {
  sessionId: "otto-1",
  state: "ready",
  offlineReason: null,
  needsYouCount: 0,
  unread: false,
  unreadItemId: null,
  unreadPreview: null,
  firstRun: false,
};

const decision: NeedsYouItem = {
  id: "T-14",
  kind: "decision",
  title: "Choose a branch base",
  where: "web-app · T-14",
  waitingSinceMs: 0,
  why: null,
  href: "/tickets/T-14",
  refs: { ticketId: "T-14", sessionId: null, elicitationId: null },
};

function setup(path = "/") {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>
      <CapabilitiesProvider info={OTTO_INFO}>
        <MemoryRouter initialEntries={[path]}>{children}</MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const { unmount } = renderHook(() => useOttoNotifications(), { wrapper });
  return { queryClient, unmount };
}

/** Preferences with a zone already set, so no test but the zone's own sends one. */
const PREFS: OttoNotificationPrefs = {
  ...DEFAULT_OTTO_NOTIFICATION_PREFS,
  quietHours: { ...DEFAULT_OTTO_NOTIFICATION_PREFS.quietHours, timezone: "UTC" },
};

/** The workday afternoon of Wednesday 2026-12-02, outside quiet hours. */
const WORKDAY = new Date(Date.UTC(2026, 11, 2, 14, 0));

beforeEach(() => {
  window.localStorage.clear();
  resetSeenStoreForTests();
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(WORKDAY);
  vi.mocked(getOttoStatus).mockResolvedValue(STATUS);
  vi.mocked(listNeedsYou).mockResolvedValue({ items: [], hasMore: false, dismissed: [] });
  vi.mocked(getOttoNotificationPrefs).mockResolvedValue(PREFS);
  vi.mocked(saveOttoNotificationPrefs).mockImplementation(async (patch) =>
    applyNotificationPrefsPatch(PREFS, patch),
  );
});

afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
  vi.mocked(deviceTimeZone).mockReturnValue("UTC");
  vi.mocked(useAppWindowFocused).mockReturnValue(true);
});

async function loaded(queryClient: QueryClient) {
  await waitFor(() => expect(queryClient.getQueryData(OTTO_QUERY_KEYS.status)).toBeDefined());
  await waitFor(() => expect(queryClient.getQueryData(OTTO_QUERY_KEYS.needsYou)).toBeDefined());
}

describe("Otto's notifications in the app", () => {
  it("toasts and alerts once for a new Needs-you item, and opens it", async () => {
    const { queryClient } = setup();
    await loaded(queryClient);
    queryClient.setQueryData(OTTO_QUERY_KEYS.needsYou, {
      items: [decision],
      hasMore: false,
      dismissed: [],
    });
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(1));
    expect(toast).toHaveBeenCalledWith("Otto · Choose a branch base", {
      id: expect.stringMatching(/^otto:item:T-14:/),
      description: "web-app · T-14",
      action: { label: "Open", onClick: expect.any(Function) },
    });
    expect(showNotification).toHaveBeenCalledWith(
      expect.objectContaining({
        title: "Otto · Choose a branch base",
        tag: expect.stringMatching(/^omnigent:otto:item:T-14:/),
        navigatePath: "/tickets/T-14",
      }),
    );
    expect(playOttoChime).not.toHaveBeenCalled();

    queryClient.setQueryData(OTTO_QUERY_KEYS.needsYou, {
      items: [{ ...decision }],
      hasMore: false,
    });
    await Promise.resolve();
    expect(toast).toHaveBeenCalledTimes(1);
    expect(showNotification).toHaveBeenCalledTimes(1);
  });

  it("notifies what arrived while the app was closed, once, after a reload", async () => {
    const first = setup();
    await loaded(first.queryClient);
    first.unmount();

    vi.mocked(listNeedsYou).mockResolvedValue({ items: [decision], hasMore: false, dismissed: [] });
    const second = setup();
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(1));
    second.unmount();

    const third = setup();
    await loaded(third.queryClient);
    await Promise.resolve();
    expect(toast).toHaveBeenCalledTimes(1);
  });

  it("notifies once across two windows showing the same list", async () => {
    const one = setup();
    const two = setup();
    await loaded(one.queryClient);
    await loaded(two.queryClient);
    one.queryClient.setQueryData(OTTO_QUERY_KEYS.needsYou, {
      items: [decision],
      hasMore: false,
      dismissed: [],
    });
    two.queryClient.setQueryData(OTTO_QUERY_KEYS.needsYou, {
      items: [decision],
      hasMore: false,
      dismissed: [],
    });
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(1));
    await Promise.resolve();
    expect(toast).toHaveBeenCalledTimes(1);
    expect(showNotification).toHaveBeenCalledTimes(1);
  });

  it("keeps Otto's own messages off the desktop by default, and chimes when asked", async () => {
    vi.mocked(getOttoNotificationPrefs).mockResolvedValue({ ...PREFS, sound: true });
    const { queryClient } = setup();
    await loaded(queryClient);
    await waitFor(() =>
      expect(queryClient.getQueryData(OTTO_QUERY_KEYS.notificationPrefs)).toBeDefined(),
    );
    queryClient.setQueryData(OTTO_QUERY_KEYS.status, {
      ...STATUS,
      unread: true,
      unreadItemId: "m1",
      unreadPreview: "The Lead replied.",
    });
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Otto",
        expect.objectContaining({ description: "The Lead replied." }),
      ),
    );
    expect(showNotification).not.toHaveBeenCalled();
    expect(playOttoChime).toHaveBeenCalledTimes(1);
  });

  it("still tells the person about Otto's messages when the Needs-you list fails", async () => {
    writeSeenRecord(EMPTY_SEEN_RECORD);
    vi.mocked(listNeedsYou).mockRejectedValue(new Error("500"));
    vi.mocked(getOttoStatus).mockResolvedValue({
      ...STATUS,
      unread: true,
      unreadItemId: "m1",
      unreadPreview: "The Lead replied.",
    });
    setup();
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Otto", expect.anything()));
  });

  it("sends this device's time zone once while none is set", async () => {
    vi.mocked(deviceTimeZone).mockReturnValue("Europe/London");
    vi.mocked(getOttoNotificationPrefs).mockResolvedValue(DEFAULT_OTTO_NOTIFICATION_PREFS);
    const { queryClient } = setup();
    await waitFor(() =>
      expect(saveOttoNotificationPrefs).toHaveBeenCalledWith(
        { quietHours: { timezone: "Europe/London" } },
        expect.anything(),
      ),
    );
    queryClient.setQueryData(OTTO_QUERY_KEYS.notificationPrefs, DEFAULT_OTTO_NOTIFICATION_PREFS);
    await Promise.resolve();
    expect(saveOttoNotificationPrefs).toHaveBeenCalledTimes(1);
  });

  it("keeps a UTC the person chose, rather than reading it as unset", async () => {
    vi.mocked(deviceTimeZone).mockReturnValue("Europe/London");
    const { queryClient } = setup();
    await waitFor(() =>
      expect(queryClient.getQueryData(OTTO_QUERY_KEYS.notificationPrefs)).toBeDefined(),
    );
    await Promise.resolve();
    expect(saveOttoNotificationPrefs).not.toHaveBeenCalled();
  });

  it("never creates Otto: it only reads its status", async () => {
    const { queryClient } = setup();
    await loaded(queryClient);
    expect(getOttoStatus).toHaveBeenCalled();
    expect(openOtto).not.toHaveBeenCalled();
  });

  it("leaves a zone the server already has", async () => {
    vi.mocked(deviceTimeZone).mockReturnValue("Europe/London");
    vi.mocked(getOttoNotificationPrefs).mockResolvedValue({
      ...DEFAULT_OTTO_NOTIFICATION_PREFS,
      quietHours: { ...DEFAULT_OTTO_NOTIFICATION_PREFS.quietHours, timezone: "Asia/Tokyo" },
    });
    const { queryClient } = setup();
    await waitFor(() =>
      expect(queryClient.getQueryData(OTTO_QUERY_KEYS.notificationPrefs)).toBeDefined(),
    );
    await Promise.resolve();
    expect(saveOttoNotificationPrefs).not.toHaveBeenCalled();
  });

  it("holds alerts while another window is looking at Otto", async () => {
    window.localStorage.setItem(VIEWING_STORAGE_KEY, JSON.stringify({ other: WORKDAY.getTime() }));
    const { queryClient } = setup();
    await loaded(queryClient);
    queryClient.setQueryData(OTTO_QUERY_KEYS.needsYou, {
      items: [decision],
      hasMore: false,
      dismissed: [],
    });
    await Promise.resolve();
    expect(toast).not.toHaveBeenCalled();
  });

  it("keeps notifying from memory when this browser blocks storage", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    const { queryClient } = setup();
    await loaded(queryClient);
    queryClient.setQueryData(OTTO_QUERY_KEYS.needsYou, {
      items: [decision],
      hasMore: false,
      dismissed: [],
    });
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(1));
    vi.restoreAllMocks();
  });

  it("keeps going when one channel fails", async () => {
    vi.mocked(toast).mockImplementationOnce(() => {
      throw new Error("toaster gone");
    });
    vi.spyOn(console, "warn").mockImplementation(() => {});
    const { queryClient } = setup();
    await loaded(queryClient);
    queryClient.setQueryData(OTTO_QUERY_KEYS.needsYou, {
      items: [decision],
      hasMore: false,
      dismissed: [],
    });
    await waitFor(() => expect(showNotification).toHaveBeenCalledTimes(1));
  });

  it("doesn't notify on Otto's page while the person is looking at it", async () => {
    const { queryClient } = setup("/otto");
    await loaded(queryClient);
    queryClient.setQueryData(OTTO_QUERY_KEYS.needsYou, {
      items: [decision],
      hasMore: false,
      dismissed: [],
    });
    await Promise.resolve();
    expect(toast).not.toHaveBeenCalled();
    expect(showNotification).not.toHaveBeenCalled();
  });

  it("does notify from Otto's page in a window the person isn't looking at", async () => {
    vi.mocked(useAppWindowFocused).mockReturnValue(false);
    const { queryClient } = setup("/otto");
    await loaded(queryClient);
    queryClient.setQueryData(OTTO_QUERY_KEYS.needsYou, {
      items: [decision],
      hasMore: false,
      dismissed: [],
    });
    await waitFor(() => expect(showNotification).toHaveBeenCalledTimes(1));
  });
});
