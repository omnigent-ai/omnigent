/** The catalog profile id the server validates surfaces against. */
export const OMNIGENT_CATALOG_ID = "urn:omnigent:a2ui:catalog:basic-subset:v1";

/** Host-owned glyph allowlist for the Icon component. */
export const ICON_NAMES = [
  "check",
  "close",
  "info",
  "warning",
  "error",
  "calendar",
  "clock",
  "search",
  "file",
  "folder",
  "user",
  "settings",
  "add",
  "remove",
  "edit",
  "send",
] as const;

export type IconName = (typeof ICON_NAMES)[number];
