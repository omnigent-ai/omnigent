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
import {
  anotherWindowViewing,
  markThisWindowViewing,
  markZoneSent,
  readSeenRecord,
  readSnoozes,
  withNotifyLock,
  writeSeenRecord,
  writeSnoozes,
  zoneAlreadySent,
} from "./ottoSeenStore";

/** How often held notifications are rechecked, so they go out when quiet hours end. */
const QUIET_RECHECK_MS = 60_000;
/** How often a window looking at Otto says so, well inside `VIEWING_STALE_MS`. */
const VIEWING_BEAT_MS = 15_000;

/** One channel failing doesn't stop the others; it's logged rather than swallowed. */
function attempt(channel: string, send: () => void): void {
  try {
    send();
  } catch (error) {
    console.warn(`[otto] ${channel} notification failed:`, error);
  }
}

export function deliverOttoNotification(
  notification: OttoNotification,
  prefs: OttoNotificationPrefs,
  navigate: (path: string) => void,
): void {
  const channels = notificationChannels(notification, prefs);
  if (channels.toast) {
    attempt("toast", () =>
      toast(notification.title, {
        id: `otto:${notification.key}`,
        description: notification.body,
        action: { label: "Open", onClick: () => navigate(notification.href) },
      }),
    );
  }
  if (channels.desktop) {
    attempt("desktop", () =>
      showNotification({
        title: notification.title,
        body: notification.body,
        tag: notification.tag,
        onClick: () => navigate(notification.href),
        navigatePath: notification.href,
      }),
    );
  }
  if (channels.sound) attempt("sound", playOttoChime);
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

  // The server reads quiet hours in UTC until it knows the person's zone, so each browser sends
  // its zone once. It can't tell that default from a chosen UTC, so it never sends it again.
  useEffect(() => {
    const stored = prefsQuery.data;
    if (!enabled || !stored || zoneSent.current) return;
    zoneSent.current = true;
    const device = deviceTimeZone();
    if (
      stored.quietHours.timezone === DEFAULT_TIMEZONE &&
      device !== DEFAULT_TIMEZONE &&
      !zoneAlreadySent()
    ) {
      savePrefs({ quietHours: { timezone: device } }, { onSuccess: markZoneSent });
    }
  }, [enabled, prefsQuery.data, savePrefs]);

  const prefs = prefsQuery.data ?? DEFAULT_OTTO_NOTIFICATION_PREFS;
  const viewingOtto = focused && pathname === rebasePath(OTTO_PAGE_PATH);
  const items = needsYou.isError ? null : (needsYou.data?.items ?? null);

  // Tell other windows while this one is looking at Otto, so they hold their alerts.
  useEffect(() => {
    if (!enabled) return;
    markThisWindowViewing(viewingOtto, Date.now());
    if (!viewingOtto) return;
    const beat = window.setInterval(() => markThisWindowViewing(true, Date.now()), VIEWING_BEAT_MS);
    return () => {
      window.clearInterval(beat);
      markThisWindowViewing(false, Date.now());
    };
  }, [enabled, viewingOtto]);

  useEffect(() => {
    if (!enabled || !status.data) return;
    // A first visit counts what's already there as seen, so it waits for the list to load.
    if (items === null && readSeenRecord() === null) return;
    const snapshot = {
      items,
      unreadKey: unreadKeyOf(status.data),
      unreadPreview: status.data.unreadPreview,
    };
    withNotifyLock(() => {
      const nowMs = Date.now();
      const planned = planOttoNotifications(readSeenRecord(), snapshot, {
        quiet: isQuietTime(prefs.quietHours, new Date(nowMs)),
        viewingOtto: viewingOtto || anotherWindowViewing(nowMs),
        nowMs,
        snoozed: readSnoozes(),
      });
      for (const notification of planned.notifications) {
        deliverOttoNotification(notification, prefs, (path) => navigate(path));
      }
      writeSeenRecord(planned.record);
      writeSnoozes(planned.snoozed);
    }).catch((error: unknown) => console.warn("[otto] notifications failed:", error));
  }, [enabled, status.data, items, prefs, viewingOtto, navigate, tick]);
}
