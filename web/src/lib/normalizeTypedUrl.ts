/** Normalize a user-typed address into a navigable URL. Like Chrome's omnibox,
 *  a DOTLESS host (e.g. `localhost`, `myhost`) gets `http://`; a host with dots
 *  gets `https://`. A `file:` URL or an absolute file path becomes a `file:` URL,
 *  which the desktop shell confirms with the user before opening.
 */
export function normalizeTypedUrl(raw: string): string {
  const trimmed = raw.trim();
  if (/^(https?:\/\/|file:)/i.test(trimmed)) return trimmed;
  // `/Users/me/site/index.html`, but not a protocol-relative `//host/path`.
  if (/^\/(?!\/)/.test(trimmed)) return toFileUrl("", trimmed);
  if (/^[a-z]:[\\/]/i.test(trimmed)) return toFileUrl("", `/${trimmed.replaceAll("\\", "/")}`);
  // A Windows network path, `\\server\share\page.html`.
  const unc = /^\\\\([^\\/]+)[\\/](.*)$/.exec(trimmed);
  if (unc) return toFileUrl(unc[1], `/${unc[2].replaceAll("\\", "/")}`);
  // Host = up to the first /?#, minus any port, so `localhost:3000/x` is dotless.
  const host = trimmed.split(/[/?#]/, 1)[0].replace(/:\d+$/, "");
  const dotless = host.length > 0 && !host.includes(".");
  return (dotless ? "http://" : "https://") + trimmed;
}

/** A `file:` URL for an absolute path, escaping `%`, `?` and `#` in file names. */
function toFileUrl(host: string, path: string): string {
  const url = new URL("file:///");
  url.host = host;
  // The pathname setter escapes `?` and `#` but keeps `%`, which would read as an escape.
  url.pathname = path.replaceAll("%", "%25");
  return url.href;
}
