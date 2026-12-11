// What a page says about an element itself through `window.omnigentPageDetails` (read by
// pageReact/bridge.ts): details only the page knows, such as which template drew it. It's the
// page's word: plain strings only, clamped, and labelled as the page's in the prompts.
import { quoted } from "./quotedText";

export interface PageDetailLine {
  label: string;
  value: string;
}

export interface PageDetails {
  lines: PageDetailLine[];
}

const MAX_LINES = 16;
const LABEL_MAX = 40;
const VALUE_MAX = 400;
/* eslint-disable no-control-regex -- stripping control characters from page text */
const CONTROL =
  /[\u0000-\u001F\u007F-\u009F\u2028\u2029\u200B\u200E\u200F\u202A-\u202E\u2060\u2066-\u2069\uFEFF]/g;
/* eslint-enable no-control-regex */
// A label names a line, like a form field: words, not markup or a second sentence.
const LABEL = /^[\p{L}\p{N}][\p{L}\p{M}\p{N} ._/()-]*$/u;

/** Control characters out, whitespace collapsed. */
function plain(value: unknown): string {
  if (typeof value !== "string") return "";
  return value.replace(CONTROL, " ").replace(/\s+/g, " ").trim();
}

/** `text` in at most `max` characters, with an ellipsis when cut (never inside a surrogate pair). */
function clamp(text: string, max: number): string {
  if (text.length <= max) return text;
  const cut = text.slice(0, max - 1);
  return `${/[\uD800-\uDBFF]$/.test(cut) ? cut.slice(0, -1) : cut}…`;
}

/** Page text as one plain line of at most `max` characters (an ellipsis when cut). */
export function clean(value: unknown, max: number): string {
  return clamp(plain(value), max);
}

/** The page's reply, checked; undefined when it isn't one or says nothing. */
export function asPageDetails(value: unknown): PageDetails | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const raw = value as Record<string, unknown>;
  const lines: PageDetailLine[] = [];
  for (const line of Array.isArray(raw.lines) ? raw.lines : []) {
    if (lines.length === MAX_LINES) break;
    if (!line || typeof line !== "object") continue;
    const { label, value: text } = line as Record<string, unknown>;
    // The label's syntax is checked before it's clamped, so a long one is shortened, not dropped.
    const name = plain(label);
    const said = clean(text, VALUE_MAX);
    if (name && said && LABEL.test(name))
      lines.push({ label: clamp(name, LABEL_MAX), value: said });
  }
  return lines.length === 0 ? undefined : { lines };
}

/** Annotate's lines: `<label> (from the page): <value>`. */
export function pageDetailLines(details: PageDetails): string[] {
  return details.lines.map(
    (line) => `${quoted(line.label)} (from the page): ${quoted(line.value)}`,
  );
}
