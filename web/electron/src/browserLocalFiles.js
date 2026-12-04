// Local HTML and PDF files in the embedded browser pane. A file opens only after
// the user approves it in main; the grant serves that file (and, for HTML, its
// folder) on a private scheme per browser partition so relative assets load.

"use strict";

const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { randomBytes } = require("node:crypto");
const { fileURLToPath, pathToFileURL } = require("node:url");

const LOCAL_FILE_SCHEME = "omnigent-local";

// Standard + secure gives each grant its own origin with fetch, modules and storage.
const LOCAL_FILE_SCHEME_PRIVILEGES = {
  standard: true,
  secure: true,
  supportFetchAPI: true,
  stream: true,
};

const HTML_EXTENSIONS = new Set([".html", ".htm", ".xhtml"]);
const OPENABLE_EXTENSIONS = new Set([...HTML_EXTENSIONS, ".pdf"]);

// Shared scratch space on POSIX systems, whichever spelling the OS or a tool uses.
const SCRATCH_FOLDERS = ["/tmp", "/private/tmp", "/var/tmp"];

/** True for a `file:` URL the user may ask the pane to open. */
function isFileUrl(url) {
  return typeof url === "string" && /^file:/i.test(url.trim());
}

/** True for a URL on the pane's private local-file scheme. */
function isLocalPageUrl(url) {
  return typeof url === "string" && url.startsWith(`${LOCAL_FILE_SCHEME}://`);
}

function grantIdOf(url) {
  if (!isLocalPageUrl(url) || !URL.canParse(url)) return null;
  return new URL(url).hostname || null;
}

/** True if `child` is `parent` or inside it. */
function isWithin(parent, child) {
  const relative = path.relative(parent, child);
  return (
    relative === "" ||
    (relative !== ".." && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative))
  );
}

/** True if any path segment below `root` is hidden, like `.git` or `.env`. */
function hasHiddenSegment(root, filePath) {
  return path
    .relative(root, filePath)
    .split(path.sep)
    .some((segment) => segment.startsWith("."));
}

/**
 * The confirmation shown before a local file opens. Pure, so its wording is testable.
 *
 * @param {{ filePath: string, root: string, scope: "folder" | "file",
 *           requestedBy?: "user" | "agent" }} grant
 * @returns {{ message: string, detail: string }}
 */
function buildLocalFilePrompt({ filePath, root, scope, requestedBy = "user" }) {
  const name = path.basename(filePath);
  const message =
    requestedBy === "agent"
      ? `The agent wants to open "${name}" in the Browser pane. Allow it?`
      : `Open "${name}" in the Browser pane?`;
  const reach =
    scope === "folder"
      ? `Omnigent will show files from this folder and its subfolders, so the page's styles, scripts and images load:\n${root}\n\n` +
        "The page's scripts can read any file in this folder and its subfolders that isn't hidden, " +
        "and send it over the network."
      : "Omnigent will show only this file.";
  return {
    message,
    detail:
      `${filePath}\n\n${reach}\n\n` +
      "This session's browser tabs, and the agent working in them, can read what they show " +
      "until you quit Omnigent. Hidden files and folders are never shown.",
  };
}

/**
 * The user's folder from Electron (`app.getPath`), which keeps localized and
 * relocated names like a OneDrive Documents folder. Null outside Electron.
 *
 * @param {"desktop" | "documents" | "downloads" | "temp"} name
 * @returns {string | null}
 */
function electronUserFolder(name) {
  try {
    return require("electron").app.getPath(name);
  } catch {
    return null;
  }
}

/**
 * What a confirmation shows for a request: the file it resolves to, or, when that can't open,
 * the path the request names as a single file. The text doesn't depend on the answer.
 *
 * @param {{ requested: string }} parsed
 * @param {{ ok: boolean, filePath?: string, root?: string, scope?: string }} found
 * @returns {{ filePath: string, root: string, scope: "folder" | "file" }}
 */
function localFilePrompt(parsed, found) {
  if (found.ok) return { filePath: found.filePath, root: found.root, scope: found.scope };
  return { filePath: parsed.requested, root: path.dirname(parsed.requested), scope: "file" };
}

/**
 * Per-partition grants for local files the user approved.
 *
 * @param {{ randomId?: () => string, realpath?: (p: string) => Promise<string>,
 *           stat?: (p: string) => Promise<import('node:fs').Stats>, homeDir?: () => string,
 *           tempDir?: () => string, userFolder?: (name: string) => string | null }} [deps]
 */
function createLocalFileGrants({
  randomId = () => randomBytes(16).toString("hex"),
  realpath = (filePath) => fs.promises.realpath(filePath),
  stat = (filePath) => fs.promises.stat(filePath),
  homeDir = () => os.homedir(),
  tempDir = () => os.tmpdir(),
  userFolder = electronUserFolder,
} = {}) {
  const byPartition = new Map(); // partition -> Map<grantId, { id, root, file, scope }>

  function grantsFor(partition) {
    let grants = byPartition.get(partition);
    if (!grants) {
      grants = new Map();
      byPartition.set(partition, grants);
    }
    return grants;
  }

  function covers(grant, filePath) {
    if (grant.scope === "file") return grant.file === filePath;
    return isWithin(grant.root, filePath) && !hasHiddenSegment(grant.root, filePath);
  }

  /** The local page URL for `filePath`, keeping a typed address's query and hash. */
  function pageUrl(grant, filePath, { search = "", hash = "" } = {}) {
    const segments = path.relative(grant.root, filePath).split(path.sep);
    const encoded = segments.map(encodeURIComponent).join("/");
    return `${LOCAL_FILE_SCHEME}://${grant.id}/${encoded}${search}${hash}`;
  }

  // Folders whose pages get only their own file: home, the user's document folders
  // and the scratch folders where downloads and temp files pile up. Folders above
  // them count too. Compared by realpath, so macOS's /tmp matches /private/tmp.
  async function sharedFolders() {
    const home = homeDir();
    const candidates = [
      home,
      tempDir(),
      ...["Desktop", "Documents", "Downloads"].map((name) => path.join(home, name)),
      ...["desktop", "documents", "downloads", "temp"].map((name) => userFolder(name)),
      ...SCRATCH_FOLDERS,
    ];
    const real = await Promise.all(
      candidates.filter(Boolean).map((dir) => realpath(dir).catch(() => null)),
    );
    return real.filter(Boolean);
  }

  /**
   * The path a `file:` address names on this computer. It reads no file, so a request can be
   * judged from it before the disk answers.
   *
   * @returns {{ ok: true, requested: string } | { ok: false, error: string }}
   */
  function parseFileUrl(fileUrl) {
    try {
      const parsed = new URL(fileUrl.trim());
      if (parsed.hostname && parsed.hostname !== "localhost") {
        return { ok: false, error: "Only files on this computer can open in the Browser pane." };
      }
      parsed.hostname = "";
      return { ok: true, requested: fileURLToPath(parsed) };
    } catch {
      return { ok: false, error: `Not a valid file address: ${fileUrl}` };
    }
  }

  /**
   * Check a typed `file:` URL: it must name an HTML or PDF file on this computer,
   * or a folder with an `index.html`.
   *
   * @returns {Promise<{ ok: true, filePath: string, root: string, scope: "folder" | "file" }
   *   | { ok: false, error: string }>}
   */
  async function inspect(fileUrl) {
    const parsed = parseFileUrl(fileUrl);
    if (!parsed.ok) return parsed;
    const requested = parsed.requested;
    let filePath;
    try {
      filePath = await realpath(requested);
      // A folder opens its index page, so a folder address shown in the bar opens again.
      if ((await stat(filePath)).isDirectory()) {
        filePath = await realpath(path.join(filePath, "index.html"));
      }
      if (!(await stat(filePath)).isFile()) throw new Error("not a file");
    } catch {
      return { ok: false, error: `File not found: ${requested}` };
    }
    if (!OPENABLE_EXTENSIONS.has(path.extname(filePath).toLowerCase())) {
      return { ok: false, error: "Only HTML and PDF files open in the Browser pane." };
    }
    if (hasHiddenSegment(path.parse(filePath).root, filePath)) {
      return { ok: false, error: "Hidden files and folders can't open in the Browser pane." };
    }
    const folder = path.dirname(filePath);
    const broad =
      folder === path.parse(folder).root ||
      (await sharedFolders()).some((shared) => isWithin(folder, shared));
    const html = HTML_EXTENSIONS.has(path.extname(filePath).toLowerCase());
    return { ok: true, filePath, root: folder, scope: html && !broad ? "folder" : "file" };
  }

  /** The grant in `partition` that already covers `filePath`, or null. */
  function find(partition, filePath) {
    for (const grant of byPartition.get(partition)?.values() ?? []) {
      if (covers(grant, filePath)) return grant;
    }
    return null;
  }

  /** Record an approved file and return its grant. */
  function add(partition, { filePath, root, scope }) {
    const grant = { id: randomId(), root, file: filePath, scope };
    grantsFor(partition).set(grant.id, grant);
    return grant;
  }

  /** True if `url` belongs to a grant in `partition`. */
  function allows(partition, url) {
    const id = grantIdOf(url);
    return !!id && !!byPartition.get(partition)?.has(id);
  }

  /** The path a local page URL names under its grant, or null if it can't be decoded safely. */
  function requestedPath(grant, url) {
    let relative;
    try {
      const { pathname } = new URL(url);
      // An encoded slash names a different path once decoded. A backslash is left to the
      // check below, which refuses it only where it is a separator.
      if (/%2f/i.test(pathname)) return null;
      relative = decodeURIComponent(pathname).replace(/^\/+/, "");
    } catch {
      return null;
    }
    // NUL could name a different path than the URL shows.
    if (relative.includes("\0") || (path.sep === "\\" && relative.includes("\\"))) return null;
    return path.join(grant.root, relative);
  }

  /** The `file:` URL a local page shows the user, or null for any other URL. */
  function displayUrl(partition, url) {
    const id = grantIdOf(url);
    const grant = id ? byPartition.get(partition)?.get(id) : null;
    if (!grant) return null;
    const { search, hash } = new URL(url);
    const target = requestedPath(grant, url);
    // Show a file address only for what the grant can serve.
    if (!target || !covers(grant, target)) return null;
    return pathToFileURL(target).href + search + hash;
  }

  /**
   * The file a request on the local scheme reads, after symlinks, or a 404.
   *
   * @returns {Promise<{ ok: true, filePath: string } | { ok: false, status: number }>}
   */
  async function resolveRequest(partition, url) {
    const id = grantIdOf(url);
    const grant = id ? byPartition.get(partition)?.get(id) : null;
    if (!grant) return { ok: false, status: 404 };
    let target = requestedPath(grant, url);
    if (!target) return { ok: false, status: 400 };
    if (!isWithin(grant.root, target) || hasHiddenSegment(grant.root, target)) {
      return { ok: false, status: 404 };
    }
    try {
      if ((await stat(target)).isDirectory()) target = path.join(target, "index.html");
      const filePath = await realpath(target);
      if (!covers(grant, filePath) || !(await stat(filePath)).isFile()) {
        return { ok: false, status: 404 };
      }
      return { ok: true, filePath };
    } catch {
      return { ok: false, status: 404 };
    }
  }

  return { inspect, parseFileUrl, find, add, allows, displayUrl, pageUrl, resolveRequest };
}

/**
 * The protocol handler for one partition: it serves only files `resolveRequest`
 * allows, read through `fetchFile` (Electron's `net.fetch` for `file:` URLs).
 *
 * @param {{ resolveRequest: (url: string) => Promise<{ ok: true, filePath: string }
 *             | { ok: false, status: number }>,
 *           fetchFile: (fileUrl: string, init: { headers: Headers }) => Promise<Response>,
 *           warn?: (message: string) => void }} deps
 * @returns {(request: Request) => Promise<Response>}
 */
function createLocalFileHandler({ resolveRequest, fetchFile, warn = () => {} }) {
  return async (request) => {
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response(null, { status: 405 });
    }
    const resolved = await resolveRequest(request.url);
    if (!resolved.ok) return new Response("Not found", { status: resolved.status });
    // Media and the PDF viewer read files in ranges.
    const headers = new Headers();
    const range = request.headers.get("range");
    if (range) headers.set("range", range);
    let response;
    try {
      response = await fetchFile(pathToFileURL(resolved.filePath).href, { headers });
    } catch (error) {
      warn(`local file read failed: ${error?.message ?? error}`);
      return new Response("Not found", { status: 404 });
    }
    const responseHeaders = new Headers(response.headers);
    // Edits on disk show on reload.
    responseHeaders.set("Cache-Control", "no-store");
    let body = response.body;
    if (request.method === "HEAD") {
      await body?.cancel().catch(() => {});
      body = null;
    }
    return new Response(body, { status: response.status, headers: responseHeaders });
  };
}

module.exports = {
  LOCAL_FILE_SCHEME,
  localFilePrompt,
  LOCAL_FILE_SCHEME_PRIVILEGES,
  buildLocalFilePrompt,
  createLocalFileGrants,
  createLocalFileHandler,
  isFileUrl,
  isLocalPageUrl,
};
