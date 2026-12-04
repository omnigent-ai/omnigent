// Otto as a notification source beside the session notifications of `useIdleNotifications`:
// same delivery path (`showNotification`, which uses the desktop app's `nativeNotify` there)
// and the same one-time permission prompt, plus an in-app toast and an optional chime.
// Mount once, app-wide. The Inbox's own notifications are untouched.
import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { showNotification } from "@/lib/browserNotifications";
import { useLocation, useNavigate, useRebasePath } from "@/lib/routing";
import { playOttoChime } from "./ottoChime";
import {
  DEFAULT_OTTO_NOTIFICATION_PREFS,
  DEFAULT_TIMEZONE,
  INITIAL_NOTIFIER_STATE,
  type OttoNotification,
  type OttoNotificationPrefs,
  OTTO_PAGE_PATH,
  deviceTimeZone,
  isQuietTime,
  notificationChannels,
  planOttoNotifications,
} from "./ottoNotifications";
import {
  useNeedsYou,
  useOttoEnabled,
  useOttoNotificationPrefs,
  useOttoStatus,
  useSaveOttoNotificationPrefs,
} from "./ottoQueries";

/** How often held notifications are rechecked, so they go out when quiet hours end. */
const QUIET_RECHECK_MS = 60_000;

function windowFocused(): boolean {
  return typeof document.hasFocus === "function" ? document.hasFocus() : true;
}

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
  const state = useRef(INITIAL_NOTIFIER_STATE);
  const [tick, setTick] = useState(0);

  useEffect(() => {
    if (!enabled) return;
    const timer = window.setInterval(() => setTick((value) => value + 1), QUIET_RECHECK_MS);
    return () => window.clearInterval(timer);
  }, [enabled]);

  const prefs = prefsQuery.data ?? DEFAULT_OTTO_NOTIFICATION_PREFS;
  const { mutate: savePrefs } = useSaveOttoNotificationPrefs();
  const zoneSent = useRef(false);

  // The server reads quiet hours in UTC until it knows the person's zone; send this device's once.
  useEffect(() => {
    const stored = prefsQuery.data;
    if (!enabled || !stored || zoneSent.current) return;
    zoneSent.current = true;
    const device = deviceTimeZone();
    if (stored.quietHours.timezone === DEFAULT_TIMEZONE && device !== DEFAULT_TIMEZONE) {
      savePrefs({ ...stored, quietHours: { ...stored.quietHours, timezone: device } });
    }
  }, [enabled, prefsQuery.data, savePrefs]);
  const onOtto = pathname === rebasePath(OTTO_PAGE_PATH);

  useEffect(() => {
    if (!enabled || !status.data || !needsYou.data) return;
    const planned = planOttoNotifications(
      state.current,
      {
        items: needsYou.data.items,
        unread: status.data.unread,
        unreadPreview: status.data.unreadPreview,
      },
      { quiet: isQuietTime(prefs.quietHours, new Date()), viewingOtto: onOtto && windowFocused() },
    );
    state.current = planned.state;
    for (const notification of planned.notifications) {
      deliverOttoNotification(notification, prefs, (path) => navigate(path));
    }
  }, [enabled, status.data, needsYou.data, prefs, onOtto, navigate, tick]);
}
