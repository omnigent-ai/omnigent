// The rows `/model`'s inline argument list offers and how a typed token ranks them; choosing
// only submits "/model <value>", so a row must be an id the built-in handler applies faithfully.

import { nativeModelLabel } from "@/lib/composerModelLabel";
import type { NativeModelOption } from "@/lib/types";

/** One row of /model's argument list. */
export interface ModelArgumentRow {
  /** What the command receives, as typing it would. */
  value: string;
  label: string;
  /** A second line, such as the catalog id behind a display name. */
  detail?: string;
  /** The choice in effect now. */
  checked: boolean;
}

/** The /model arguments the built-in handler reads as a reset, not a model id. */
export const MODEL_RESET_KEYWORDS: readonly string[] = ["default", "off", "reset"];

/** What the Default row submits: the handler reads it as a reset to the agent's model. */
export const MODEL_DEFAULT_VALUE = "default";

/** Whether any row is a real model id, as opposed to only the synthetic Default row. */
export function hasCatalogRow(rows: readonly ModelArgumentRow[]): boolean {
  return rows.some((row) => row.value !== MODEL_DEFAULT_VALUE);
}

/**
 * The session's model rows, plus Default where the session can go back to the agent's
 * own model. Rows the handler would misapply are left out: ids with whitespace (the
 * handler reads one token), the reset keywords, and Fusion pairings (a typed `fusion`
 * id isn't what the picker's Fusion row applies).
 */
export function modelArgumentRows(
  options: readonly NativeModelOption[],
  {
    current,
    offersDefault,
    routingOn = false,
  }: { current: string | null; offersDefault: boolean; routingOn?: boolean },
): ModelArgumentRow[] {
  const checked = (value: string | null) => !routingOn && current === value;
  const rows: ModelArgumentRow[] = [];
  const seenIds = new Set<string>();
  for (const option of options) {
    if (option.fusion !== undefined) continue;
    // Rows come off the wire, where a vendor catalog can send a null id.
    if (typeof option.id !== "string" || !/^\S+$/.test(option.id)) continue;
    if (MODEL_RESET_KEYWORDS.includes(option.id.toLowerCase())) continue;
    // One row per id: the first wins, so keys never collide and no id is doubly checked.
    if (seenIds.has(option.id)) continue;
    seenIds.add(option.id);
    const label = nativeModelLabel(option);
    rows.push({
      value: option.id,
      label,
      ...(option.id !== label ? { detail: option.id } : {}),
      checked: checked(option.id),
    });
  }
  if (offersDefault) {
    rows.push({
      value: MODEL_DEFAULT_VALUE,
      label: "Default",
      detail: "Resets to the agent's model",
      checked: checked(null),
    });
  }
  return rows;
}

/** The index of the exact id-or-label match to auto-highlight, or -1 when none or nothing typed. */
export function exactMatchIndex(rows: readonly ModelArgumentRow[], filter: string): number {
  const needle = filter.toLowerCase();
  if (!needle) return -1;
  return rows.findIndex(
    (row) => row.value.toLowerCase() === needle || row.label.toLowerCase() === needle,
  );
}

function tierOf(id: string, label: string, needle: string): number {
  if (id === needle) return 0;
  if (label === needle) return 1;
  if (id.startsWith(needle)) return 2;
  if (label.startsWith(needle)) return 3;
  return id.includes(needle) || label.includes(needle) ? 4 : -1;
}

/**
 * Rows matching `filter`, best first: exact id, exact label, id prefix, label prefix,
 * then substring; catalog order within a tier, all case-insensitive.
 */
export function rankModelArgumentRows(
  rows: readonly ModelArgumentRow[],
  filter: string,
): ModelArgumentRow[] {
  const needle = filter.toLowerCase();
  if (!needle) return [...rows];
  return rows
    .map((row, index) => ({
      row,
      index,
      tier: tierOf(row.value.toLowerCase(), row.label.toLowerCase(), needle),
    }))
    .filter((entry) => entry.tier >= 0)
    .sort((a, b) => a.tier - b.tier || a.index - b.index)
    .map((entry) => entry.row);
}

/**
 * The token after "/model " with the caret collapsed at its end, or null when the draft
 * isn't one: a multi-token argument keeps the list closed so Enter uses the text as typed.
 */
export function slashModelFilter(text: string, caret: number): string | null {
  if (caret !== text.length) return null;
  const token = /^\/model (\S*)$/i.exec(text)?.[1];
  // A command or skill token belongs to command completion, not this list.
  if (token === undefined || token.startsWith("/") || token.startsWith("$")) return null;
  return token;
}
