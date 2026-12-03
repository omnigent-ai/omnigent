import type { ModelPickerRow } from "@/lib/modelPickerRows";

export type CatalogStatus = "loading" | "error" | "ready";
export interface SlashArgumentStage {
  command: string;
  filter: string;
  options: ModelPickerRow[];
  status: CatalogStatus;
  retry?: () => void;
}

function tierOf(id: string, label: string, needle: string): number {
  if (id === needle) return 0;
  if (label === needle) return 1;
  if (id.startsWith(needle)) return 2;
  if (label.startsWith(needle)) return 3;
  if (id.includes(needle) || label.includes(needle)) return 4;
  return -1;
}

export function rankModelRows(rows: readonly ModelPickerRow[], filter: string): ModelPickerRow[] {
  const needle = filter.toLowerCase();
  if (!needle) return [...rows];
  const tiers: ModelPickerRow[][] = [[], [], [], [], []];
  for (const row of rows) {
    const id = row.id?.toLowerCase() ?? "";
    const label = row.label.toLowerCase();
    const tier = tierOf(id, label, needle);
    if (tier >= 0) tiers[tier].push(row);
  }
  return tiers.flat();
}

export function slashArgumentStage(
  text: string,
  caret: number,
  rows: readonly ModelPickerRow[],
  status: CatalogStatus,
  retry?: () => void,
): SlashArgumentStage | null {
  if (caret !== text.length) return null;
  const match = /^(\/model) ([^\r\n]*)$/i.exec(text);
  if (!match) return null;
  const filter = match[2].trim();
  // Submit's /model handler takes only the first token, so a multi-token
  // argument keeps the list closed and its "as typed" hint honest.
  if (/\s/.test(filter)) return null;
  return {
    command: match[1],
    filter,
    options: rankModelRows(rows, filter),
    status,
    retry,
  };
}
