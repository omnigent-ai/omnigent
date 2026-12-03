/** Normalize a user-typed address into a navigable URL. Like Chrome's omnibox,
 *  a DOTLESS host (e.g. `localhost`, `myhost`) gets `http://`; a host with dots
 *  gets `https://`. A `file:` URL or an absolute file path becomes a `file:` URL,
 *  which the desktop shell confirms with the user before opening.
 */
export function normalizeTypedUrl(raw: string): string {
  const trimmed = raw.trim();
  if (/^(https?:\/\/|file:)/i.test(trimmed)) return trimmed;
  // `/Users/me/site/index.html`, but not a protocol-relative `//host/path`.
  if (/^\/(?!\/)/.test(trimmed)) return new URL(`file://${trimmed}`).href;
  if (/^[a-z]:[\\/]/i.test(trimmed)) {
    return new URL(`file:///${trimmed.replaceAll("\\", "/")}`).href;
  }
  // Host = up to the first /?#, minus any port, so `localhost:3000/x` is dotless.
  const host = trimmed.split(/[/?#]/, 1)[0].replace(/:\d+$/, "");
  const dotless = host.length > 0 && !host.includes(".");
  return (dotless ? "http://" : "https://") + trimmed;
}
