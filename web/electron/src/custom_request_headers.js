// Validated debug-only request headers (Debug → Custom Request Headers…) and
// the request hook that localhost_cors.js composes into its listener.

"use strict";

const MAX_HEADERS = 20;
const MAX_NAME_LENGTH = 128;
const MAX_VALUE_LENGTH = 4096;

/** RFC 9110 `token`: the characters a header field name may use. */
const HEADER_NAME_PATTERN = /^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/;

/**
 * Whether a field value carries a control character. A line break would let a
 * value smuggle in a second header.
 *
 * @param {string} value
 * @returns {boolean}
 */
function hasControlCharacter(value) {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code < 0x20 || code === 0x7f) return true;
  }
  return false;
}

/**
 * Names that can't be set: the Fetch standard's forbidden request headers,
 * which the network stack owns (the `Proxy-` and `Sec-` prefixes are checked
 * separately), plus `Authorization`, because a credential must not be kept in
 * the plain-text settings file.
 */
const BLOCKED_NAMES = new Set([
  "accept-charset",
  "accept-encoding",
  "access-control-request-headers",
  "access-control-request-method",
  "authorization",
  "connection",
  "content-length",
  "cookie",
  "cookie2",
  "date",
  "dnt",
  "expect",
  "host",
  "keep-alive",
  "origin",
  "referer",
  "set-cookie",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
  "via",
]);

/**
 * Why a header name can't be used, or null when it can.
 *
 * @param {string} name Trimmed header name.
 * @returns {string | null}
 */
function headerNameProblem(name) {
  if (name === "") return "Enter a header name.";
  if (name.length > MAX_NAME_LENGTH) {
    return `Header names can be at most ${MAX_NAME_LENGTH} characters.`;
  }
  if (!HEADER_NAME_PATTERN.test(name)) {
    return `"${name}" is not a valid header name. Use letters, digits and dashes.`;
  }
  const lower = name.toLowerCase();
  if (BLOCKED_NAMES.has(lower) || lower.startsWith("sec-") || lower.startsWith("proxy-")) {
    return `The ${name} header can't be set here.`;
  }
  return null;
}

/**
 * Validate a list typed into the editor. Rows whose name and value are both
 * blank are dropped; anything else must be a usable header.
 *
 * @param {unknown} input
 * @returns {{ ok: true, headers: { name: string, value: string }[] } |
 *   { ok: false, error: string }}
 */
function validateCustomRequestHeaders(input) {
  if (!Array.isArray(input)) return { ok: false, error: "Headers must be a list." };
  const headers = [];
  const seen = new Set();
  for (const row of input) {
    const name = typeof row?.name === "string" ? row.name.trim() : "";
    const value = typeof row?.value === "string" ? row.value.trim() : "";
    if (name === "" && value === "") continue;
    const problem = headerNameProblem(name);
    if (problem) return { ok: false, error: problem };
    if (value === "") return { ok: false, error: `Enter a value for ${name}.` };
    if (value.length > MAX_VALUE_LENGTH) {
      return {
        ok: false,
        error: `The value for ${name} can be at most ${MAX_VALUE_LENGTH} characters.`,
      };
    }
    if (hasControlCharacter(value)) {
      return { ok: false, error: `The value for ${name} contains a control character.` };
    }
    const lower = name.toLowerCase();
    if (seen.has(lower)) return { ok: false, error: `${name} is listed more than once.` };
    seen.add(lower);
    headers.push({ name, value });
  }
  if (headers.length > MAX_HEADERS) {
    return { ok: false, error: `You can set at most ${MAX_HEADERS} headers.` };
  }
  return { ok: true, headers };
}

/**
 * The usable headers in a saved settings value. Unlike the editor's
 * validation this never fails: a hand-edited or corrupt entry is skipped so
 * one bad row can't take the rest down or break a request.
 *
 * @param {unknown} saved The `custom_request_headers` value from settings.json.
 * @returns {{ name: string, value: string }[]}
 */
function savedCustomRequestHeaders(saved) {
  if (!Array.isArray(saved)) return [];
  const headers = [];
  const seen = new Set();
  for (const row of saved) {
    if (headers.length >= MAX_HEADERS) break;
    const result = validateCustomRequestHeaders([row]);
    if (!result.ok || result.headers.length === 0) continue;
    const [header] = result.headers;
    const lower = header.name.toLowerCase();
    if (seen.has(lower)) continue;
    seen.add(lower);
    headers.push(header);
  }
  return headers;
}

/**
 * The http(s) origin a request is bound for, with WebSocket schemes mapped to
 * the scheme of the page that opens them (`wss://h` → `https://h`), so a
 * socket to a connected server matches that server's origin.
 *
 * @param {string} url
 * @returns {string | null}
 */
function requestTargetOrigin(url) {
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  if (parsed.protocol === "http:" || parsed.protocol === "https:") return parsed.origin;
  if (parsed.protocol === "ws:") return `http://${parsed.host}`;
  if (parsed.protocol === "wss:") return `https://${parsed.host}`;
  return null;
}

/**
 * Build the request-headers hook localhost_cors.js composes into the shell
 * session's onBeforeSendHeaders listener.
 *
 * @param {{
 *   getHeaders: () => { name: string, value: string }[],
 *   isServerOrigin: (origin: string) => boolean,
 * }} deps `getHeaders` returns the active headers (empty when none);
 *   `isServerOrigin` says whether an origin is a server a window is connected to.
 * @returns {(details: { url: string, requestHeaders?: Record<string, string> }) =>
 *   Record<string, string> | null} The request's headers with the custom ones
 *   applied, or null to leave the request untouched.
 */
function createCustomRequestHeadersHook({ getHeaders, isServerOrigin }) {
  return (details) => {
    const headers = getHeaders();
    if (headers.length === 0) return null;
    const origin = requestTargetOrigin(details.url);
    if (origin === null || !isServerOrigin(origin)) return null;
    const custom = new Map(headers.map((header) => [header.name.toLowerCase(), header]));
    // A custom header replaces the request's own header of that name, whatever its case.
    const kept = Object.entries(details.requestHeaders ?? {}).filter(
      ([name]) => !custom.has(name.toLowerCase()),
    );
    // fromEntries defines own properties, so a name like `__proto__` is still sent.
    return Object.fromEntries([...kept, ...headers.map(({ name, value }) => [name, value])]);
  };
}

module.exports = {
  MAX_HEADERS,
  MAX_NAME_LENGTH,
  MAX_VALUE_LENGTH,
  validateCustomRequestHeaders,
  savedCustomRequestHeaders,
  requestTargetOrigin,
  createCustomRequestHeadersHook,
};
