import { settingsEntry } from "./types";

export const NOTIFICATION_MODE_ENTRY = settingsEntry({
  id: "notification-mode",
  section: "notifications",
  available: ({ notificationSettings }) => notificationSettings,
  label: "When to notify",
  description: "Choose whether to notify while viewing the active conversation.",
  keywords: ["notifications", "alerts", "focused", "away"],
  choices: ["When I’m away from the conversation", "Always"],
});

export const NOTIFICATION_SOUND_ENABLED_ENTRY = settingsEntry({
  id: "notification-sound-enabled",
  section: "notifications",
  available: ({ notificationSettings }) => notificationSettings,
  label: "Play notification sound",
  description: "Play a sound when a notification is delivered.",
  keywords: ["notification", "sound", "audio"],
});

export const NOTIFICATION_SOUND_ENTRY = settingsEntry({
  id: "notification-sound-choice",
  section: "notifications",
  available: ({ notificationSettings }) => notificationSettings,
  label: "Notification sound",
  description: "Choose and preview the notification sound.",
  keywords: ["notification", "sound", "audio"],
  parts: { select: "Notification sound", preview: "Preview sound" },
  overlays: { select: { runtimeChoices: {} } },
  focus: "select",
});

export const NOTIFICATION_TEST_ENTRY = settingsEntry({
  id: "notification-test",
  section: "notifications",
  available: ({ notificationSettings }) => notificationSettings,
  label: "Try it out",
  description: "Send a test notification or open macOS notification settings.",
  keywords: ["notification", "test", "macos", "system settings"],
  parts: { test: "Send test notification", settings: "Open macOS notification settings" },
  focus: "test",
});

export const NOTIFICATION_SETTINGS = [
  NOTIFICATION_MODE_ENTRY,
  NOTIFICATION_SOUND_ENABLED_ENTRY,
  NOTIFICATION_SOUND_ENTRY,
  NOTIFICATION_TEST_ENTRY,
] as const;
