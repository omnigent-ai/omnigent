import { normalizePinnableUrl } from "@/lib/pinnedSessionLinks";

/** Longest inline-code span that can still become a link. */
export const MAX_INLINE_CODE_URL_LENGTH = 2048;

// Printable ASCII other than space and backslash. This keeps out whitespace,
// control, zero-width and bidi characters that could disguise the address, and
// backslashes, which the URL parser reads as `/` and so can move the host.
const PLAIN_URL_TEXT = /^[\x21-\x5b\x5d-\x7e]+$/;
const WEB_URL = /^https?:\/\/[^/]/i;
// A bare local dev-server address must name its port, so `localhost` alone stays text.
const BARE_LOCAL_ADDRESS = /^(?:localhost|127\.0\.0\.1|\[::1\]):\d{1,5}(?:[/?#]|$)/i;

/**
 * The link target for an inline-code span that is exactly one web address, or
 * null when the span should stay literal code. The target is the span's own
 * text; a bare `localhost:PORT`, `127.0.0.1:PORT` or `[::1]:PORT` address gets
 * `http://` in front.
 */
export function inlineCodeUrlHref(text: string): string | null {
  const trimmed = text.trim();
  if (trimmed.length > MAX_INLINE_CODE_URL_LENGTH || !PLAIN_URL_TEXT.test(trimmed)) return null;
  let href: string;
  if (WEB_URL.test(trimmed)) href = trimmed;
  else if (BARE_LOCAL_ADDRESS.test(trimmed)) href = `http://${trimmed}`;
  else return null;
  // Only http(s) without a user name or password. The normalized URL is a
  // check only: it rewrites `0.0.0.0`, and the link keeps the text as written.
  return normalizePinnableUrl(href) ? href : null;
}
