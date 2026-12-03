import type { ModelPickerRow } from "@/lib/modelPickerRows";

export type CatalogStatus = "loading" | "error" | "ready";
export interface SlashArgumentStage {
  command: string;
  filter: string;
  options: ModelPickerRow[];
  status: CatalogStatus;
  retry?: () => void;
  empty: boolean;
}

export function rankModelRows(rows: readonly ModelPickerRow[], filter: string): ModelPickerRow[] {
  const needle = filter.toLowerCase();
  if (!needle) return [...rows];
  const tiers: ModelPickerRow[][] = [[], [], [], [], []];
  for (const row of rows) {
    const id = row.id?.toLowerCase() ?? "";
    const label = row.label.toLowerCase();
    const tier =
      id === needle
        ? 0
        : label === needle
          ? 1
          : id.startsWith(needle)
            ? 2
            : label.startsWith(needle)
              ? 3
              : id.includes(needle) || label.includes(needle)
                ? 4
                : -1;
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
  return {
    command: match[1],
    filter,
    options: rankModelRows(rows, filter),
    status,
    retry,
    empty: rows.length === 0,
  };
}
