// Find in a terminal's output: the find bar's options as xterm search options, its status line,
// and the match colors. The search itself is xterm's search addon, run by TerminalSession.

import type { ISearchOptions } from "@xterm/addon-search";
import type { IBuffer } from "@xterm/xterm";
import { endsInWideWrapPadding } from "./TerminalLinkProvider";
import type { FindOptions } from "@/components/FindBar";
import { isHexColor, mixHexColors } from "@/lib/customTheme";
import { getStyleRoot } from "@/lib/host";

/** How many matches are highlighted and counted; past it the count reads "1000+". */
export const TERMINAL_FIND_LIMIT = 1000;

/** Which match is selected among how many, as the search addon reports them. */
export interface TerminalFindResults {
  /** Zero-based, or -1 when the selected match is past the counted ones. */
  index: number;
  count: number;
}

/** Where the selected match starts in the scrollback, and its text. */
export interface TerminalFindAnchor {
  row: number;
  col: number;
  text: string;
}

/**
 * The `length` characters of `buffer` from `row` and `col`, following soft wraps onto later rows
 * as a selection reads them: without the padding cell before a wide character that wrapped early.
 */
export function bufferTextAt(
  buffer: Pick<IBuffer, "getLine" | "getNullCell" | "length">,
  row: number,
  col: number,
  length: number,
): string {
  const cell = buffer.getNullCell();
  let text = "";
  let line = buffer.getLine(row);
  let start = col;
  for (let index = row; line && text.length < length; index += 1) {
    const next = index + 1 < buffer.length ? buffer.getLine(index + 1) : undefined;
    const rowText = line.translateToString(false, start);
    text += endsInWideWrapPadding(line, next, cell) ? rowText.slice(0, -1) : rowText;
    if (!next?.isWrapped) break;
    line = next;
    start = 0;
  }
  return text.slice(0, length);
}

/** Match backgrounds: every match dim, the selected one strong, as the app's other finds paint. */
export interface TerminalFindColors {
  match: string;
  activeMatch: string;
}

/** The app's find highlight, the same amber as the file and diff finds. */
const FALLBACK_HIGHLIGHT = "#d4972a";

/**
 * The find colors over `background`. xterm takes only opaque `#rrggbb` backgrounds, so the
 * highlight is blended into the terminal's background rather than drawn translucent over it.
 */
export function terminalFindColors(background: string, highlight: string): TerminalFindColors {
  const accent = isHexColor(highlight) ? highlight : FALLBACK_HIGHLIGHT;
  if (!isHexColor(background)) return { match: accent, activeMatch: accent };
  return {
    match: mixHexColors(background, accent, 0.3),
    activeMatch: mixHexColors(background, accent, 0.7),
  };
}

/** The theme's find highlight (`--warning`), read where the app's styles apply. */
export function readFindHighlight(): string {
  const root = getStyleRoot();
  if (!root) return FALLBACK_HIGHLIGHT;
  const value = getComputedStyle(root).getPropertyValue("--warning").trim();
  return isHexColor(value) ? value : FALLBACK_HIGHLIGHT;
}

/** Whether `query` can be searched with `options`: a regular expression has to compile. */
export function isSearchableQuery(query: string, options: FindOptions): boolean {
  if (!options.regexp) return true;
  try {
    return RegExp(query) instanceof RegExp;
  } catch {
    return false;
  }
}

/** The find bar's options as search addon options, highlighting every match in `colors`. */
export function terminalSearchOptions(
  options: FindOptions,
  colors: TerminalFindColors,
): ISearchOptions {
  return {
    caseSensitive: options.caseSensitive,
    wholeWord: options.wholeWord,
    regex: options.regexp,
    decorations: {
      matchBackground: colors.match,
      matchOverviewRuler: colors.match,
      activeMatchBackground: colors.activeMatch,
      activeMatchColorOverviewRuler: colors.activeMatch,
    },
  };
}

/** The find bar's status: "3 of 12", "1000+ results", "No results", or empty without a query. */
export function terminalFindStatus(
  query: string,
  searchable: boolean,
  results: TerminalFindResults | null,
): string {
  if (!query) return "";
  if (!searchable) return "Invalid expression";
  if (results === null) return "";
  if (results.count === 0) return "No results";
  const count = `${results.count}${results.count >= TERMINAL_FIND_LIMIT ? "+" : ""}`;
  if (results.index < 0) return `${count} ${results.count === 1 ? "result" : "results"}`;
  return `${results.index + 1} of ${count}`;
}
