// Otto as a notification source beside the session notifications of `useIdleNotifications`:
// same delivery path (`showNotification`, which uses the desktop app's `nativeNotify` there)
// and the same one-time permission prompt, plus an in-app toast and an optional chime.
// Mount once, app-wide. The Inbox's own notifications are untouched.
//
// What has been told is kept in one record every tab and window shares, and planning and
// delivery run under one lock, so each item notifies once across them all and across reloads.
import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { showNotification } from "@/lib/browserNotifications";
import { useLocation, useNavigate, useRebasePath } from "@/lib/routing";
import { useAppWindowFocused } from "@/lib/windowFocus";
import { playOttoChime } from "./ottoChime";
import {
  DEFAULT_OTTO_NOTIFICATION_PREFS,
  DEFAULT_TIMEZONE,
  type OttoNotification,
  type OttoNotificationPrefs,
  OTTO_PAGE_PATH,
  deviceTimeZone,
  isQuietTime,
  notificationChannels,
  planOttoNotifications,
  unreadKeyOf,
} from "./ottoNotifications";
import {
  useNeedsYou,
  useOttoEnabled,
  useOttoNotificationPrefs,
  useOttoStatus,
  useSaveOttoNotificationPrefs,
} from "./ottoQueries";
import { readSeenRecord, withNotifyLock, writeSeenRecord } from "./ottoSeenStore";

/** How often held notifications are rechecked, so they go out when quiet hours end. */
const QUIET_RECHECK_MS = 60_000;

export function deliverOttoNotification(
  notification: OttoNotification,
  prefs: OttoNotificationPrefs,
  navigate: (path: string) => void,
): void {
  const channels = notificationChannels(notification, prefs);
  if (channels.toast) {
    toast(notification.title, {
      id: `otto:${notification.key}`,
      description: notification.body,
      action: { label: "Open", onClick: () => navigate(notification.href) },
    });
  }
  if (channels.desktop) {
    showNotification({
      title: notification.title,
      body: notification.body,
      tag: `omnigent:otto:${notification.key}`,
      onClick: () => navigate(notification.href),
      navigatePath: notification.href,
    });
  }
  if (channels.sound) playOttoChime();
}

export function useOttoNotifications(): void {
  const enabled = useOttoEnabled();
  const status = useOttoStatus();
  const needsYou = useNeedsYou();
  const prefsQuery = useOttoNotificationPrefs();
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const rebasePath = useRebasePath();
  const focused = useAppWindowFocused();
  const [tick, setTick] = useState(0);
  const { mutate: savePrefs } = useSaveOttoNotificationPrefs();
  const zoneSent = useRef(false);

  useEffect(() => {
    if (!enabled) return;
    const timer = window.setInterval(() => setTick((value) => value + 1), QUIET_RECHECK_MS);
    return () => window.clearInterval(timer);
  }, [enabled]);

  // The server reads quiet hours in UTC until it knows the person's zone; send this device's once.
  useEffect(() => {
    const stored = prefsQuery.data;
    if (!enabled || !stored || zoneSent.current) return;
    zoneSent.current = true;
    const device = deviceTimeZone();
    if (stored.quietHours.timezone === DEFAULT_TIMEZONE && device !== DEFAULT_TIMEZONE) {
      savePrefs({ quietHours: { timezone: device } });
    }
  }, [enabled, prefsQuery.data, savePrefs]);

  const prefs = prefsQuery.data ?? DEFAULT_OTTO_NOTIFICATION_PREFS;
  const viewingOtto = focused && pathname === rebasePath(OTTO_PAGE_PATH);
  const items = needsYou.isError ? null : (needsYou.data?.items ?? null);

  useEffect(() => {
    if (!enabled || !status.data) return;
    // A first visit counts what's already there as seen, so it waits for the list to load.
    if (items === null && readSeenRecord() === null) return;
    const snapshot = {
      items,
      unreadKey: unreadKeyOf(status.data),
      unreadPreview: status.data.unreadPreview,
    };
    void withNotifyLock(() => {
      const planned = planOttoNotifications(readSeenRecord(), snapshot, {
        quiet: isQuietTime(prefs.quietHours, new Date()),
        viewingOtto,
        nowMs: Date.now(),
      });
      writeSeenRecord(planned.record);
      for (const notification of planned.notifications) {
        deliverOttoNotification(notification, prefs, (path) => navigate(path));
      }
    });
  }, [enabled, status.data, items, prefs, viewingOtto, navigate, tick]);
}
