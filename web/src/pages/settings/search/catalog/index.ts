// Every searchable Settings row, by section. A new section is a type error here until it
// lists its rows, even if it has none yet.

import type { SettingsSectionId } from "@/shell/settingsNav";

import { ACCOUNT_SETTINGS } from "./account";
import { ADMIN_SETTINGS } from "./admin";
import { APPEARANCE_SETTINGS } from "./appearance";
import { ARCHIVED_SETTINGS } from "./archived";
import { CLI_SETTINGS } from "./cli";
import { CUSTOM_AGENTS_SETTINGS } from "./customAgents";
import { GENERAL_SETTINGS, MANAGED_MEMORY_ENTRY } from "./general";
import { GIT_SETTINGS } from "./git";
import { HARNESS_SETTINGS } from "./harnesses";
import { IMPORT_SETTINGS } from "./import";
import { INTEGRATION_SETTINGS } from "./integrations";
import { MCP_SETTINGS } from "./mcp";
import { MEMBERS_SETTINGS } from "./members";
import { NOTIFICATION_SETTINGS } from "./notifications";
import { POLICIES_SETTINGS } from "./policies";
import { SHARING_SETTINGS } from "./sharing";
import { SHORTCUTS_SETTINGS } from "./shortcuts";
import type { SettingsEntry } from "./types";
import { UPDATES_SETTINGS } from "./updates";
import { VOICE_SETTINGS } from "./voice";

export const SECTION_CATALOGS: Readonly<Record<SettingsSectionId, readonly SettingsEntry[]>> = {
  notifications: NOTIFICATION_SETTINGS,
  appearance: APPEARANCE_SETTINGS,
  harnesses: HARNESS_SETTINGS,
  "custom-agents": CUSTOM_AGENTS_SETTINGS,
  general: GENERAL_SETTINGS,
  git: GIT_SETTINGS,
  voice: VOICE_SETTINGS,
  integrations: INTEGRATION_SETTINGS,
  mcp: MCP_SETTINGS,
  // Its other rows are generated from the shortcut registry; see shortcutEntries.ts.
  shortcuts: SHORTCUTS_SETTINGS,
  import: IMPORT_SETTINGS,
  "managed-memory": [MANAGED_MEMORY_ENTRY],
  account: ACCOUNT_SETTINGS,
  admin: ADMIN_SETTINGS,
  members: MEMBERS_SETTINGS,
  policies: POLICIES_SETTINGS,
  sharing: SHARING_SETTINGS,
  archived: ARCHIVED_SETTINGS,
  cli: CLI_SETTINGS,
  updates: UPDATES_SETTINGS,
};

export const SETTINGS_ENTRIES: readonly SettingsEntry[] = Object.values(SECTION_CATALOGS).flat();

const ENTRIES_BY_ID = new Map(SETTINGS_ENTRIES.map((entry) => [entry.id, entry]));

export function settingsEntryById(id: string): SettingsEntry | undefined {
  return ENTRIES_BY_ID.get(id);
}
