// Per-device choice of where to switch between a session and its nested agents:
// grouped under the parent in the sidebar, or from a menu beside the session title.

import { createStoredChoicePreference } from "./storedChoicePreference";

export const NESTED_AGENTS_PLACEMENT_STORAGE_KEY = "omnigent:nested-agents-placement";

export const nestedAgentsPlacements = ["sidebar", "title"] as const;
export type NestedAgentsPlacement = (typeof nestedAgentsPlacements)[number];

export const DEFAULT_NESTED_AGENTS_PLACEMENT: NestedAgentsPlacement = "sidebar";

const preference = createStoredChoicePreference(
  NESTED_AGENTS_PLACEMENT_STORAGE_KEY,
  nestedAgentsPlacements,
  DEFAULT_NESTED_AGENTS_PLACEMENT,
);

/** Read the preference; storage errors and unknown values mean the default. */
export const readNestedAgentsPlacement = preference.read;

/** Persist the preference and notify sidebars and headers already on screen. */
export const writeNestedAgentsPlacement = preference.write;

/** Re-read after a same-tab write that bypassed `writeNestedAgentsPlacement` (settings import). */
export const notifyNestedAgentsPlacementChanged = preference.notifyChanged;

/** Live value of the preference, including changes made in other windows. */
export const useNestedAgentsPlacement = preference.use;
