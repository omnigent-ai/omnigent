/**
 * Sanitize a server-supplied display name: strip control and invisible format
 * characters (bidi overrides, zero-width marks), collapse whitespace, and cap
 * at 80 user-perceived characters. Null when empty or non-string.
 */
const MAX_SERVER_NAME_LENGTH = 80;

export function sanitizeServerName(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  // Collapse whitespace first so tabs/newlines become spaces before stripping
  // remaining control and invisible format characters (bidi overrides, ZWJ/ZWNJ).
  const cleaned = raw
    .replace(/\s+/g, " ")
    .replace(/[\p{Cc}\p{Cf}]/gu, "")
    .trim();
  if (!cleaned) return null;
  const graphemes =
    typeof Intl !== "undefined" && typeof Intl.Segmenter === "function"
      ? Array.from(
          new Intl.Segmenter(undefined, { granularity: "grapheme" }).segment(cleaned),
          (s) => s.segment,
        )
      : Array.from(cleaned);
  const name =
    graphemes.length > MAX_SERVER_NAME_LENGTH
      ? graphemes.slice(0, MAX_SERVER_NAME_LENGTH).join("").trimEnd()
      : cleaned;
  return name || null;
}

/**
 * Format a browser tab title, appending the server's display name when set so
 * tabs open against different servers stay distinct at a glance.
 */
export function formatTabTitle(title: string, serverName: string | null | undefined): string {
  const clean = sanitizeServerName(serverName);
  if (!clean || clean === title) return title;
  return `${title} · ${clean}`;
}

/**
 * The name a server gave itself, looked up by the origin of `url`, or null.
 * Display only: a server can call itself anything, so show its host too.
 *
 * @param serverNames Origin → name, from the desktop shell.
 * @param url Any URL on the server.
 */
export function ownServerName(
  serverNames: Record<string, string> | undefined,
  url: string,
): string | null {
  if (!serverNames) return null;
  try {
    const origin = new URL(url).origin;
    return Object.hasOwn(serverNames, origin) ? serverNames[origin] : null;
  } catch {
    return null;
  }
}
