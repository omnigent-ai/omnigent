"use strict";

// Serves a session's workspace to its Browser tabs from a loopback origin, so an
// HTML page's relative stylesheets, scripts and images load as they would from a
// dev server. Each session gets an unguessable origin,
// `http://p-<token>.localhost:<port>`, and the bytes come from the app page that
// asked for it, through the session's own file API: a preview can read only
// what that page can already read, wherever the session's host runs.

const http = require("node:http");
const { randomBytes } = require("node:crypto");

// Pages read whole files through IPC, so bound what one response holds.
const MAX_PREVIEW_FILE_BYTES = 64 * 1024 * 1024;
const PREVIEW_READ_TIMEOUT_MS = 30_000;

const CONTENT_TYPES = new Map([
  ["html", "text/html; charset=utf-8"],
  ["htm", "text/html; charset=utf-8"],
  ["css", "text/css; charset=utf-8"],
  ["js", "text/javascript; charset=utf-8"],
  ["mjs", "text/javascript; charset=utf-8"],
  ["json", "application/json; charset=utf-8"],
  ["map", "application/json; charset=utf-8"],
  ["txt", "text/plain; charset=utf-8"],
  ["md", "text/plain; charset=utf-8"],
  ["csv", "text/csv; charset=utf-8"],
  ["xml", "application/xml; charset=utf-8"],
  ["svg", "image/svg+xml"],
  ["png", "image/png"],
  ["jpg", "image/jpeg"],
  ["jpeg", "image/jpeg"],
  ["gif", "image/gif"],
  ["webp", "image/webp"],
  ["avif", "image/avif"],
  ["ico", "image/x-icon"],
  ["woff", "font/woff"],
  ["woff2", "font/woff2"],
  ["ttf", "font/ttf"],
  ["otf", "font/otf"],
  ["wasm", "application/wasm"],
  ["pdf", "application/pdf"],
  ["mp3", "audio/mpeg"],
  ["wav", "audio/wav"],
  ["mp4", "video/mp4"],
  ["webm", "video/webm"],
]);

const RESPONSE_HEADERS = {
  // Edits show on the next reload.
  "Cache-Control": "no-store",
  "X-Content-Type-Options": "nosniff",
  // Keep the origin's token out of requests to other sites.
  "Referrer-Policy": "no-referrer",
  "Cross-Origin-Resource-Policy": "same-origin",
};

const PREVIEW_HOST = /^p-([0-9a-f]{32})\.localhost:(\d+)$/;

function contentTypeFor(path) {
  const extension = /\.([^./]+)$/.exec(path)?.[1].toLowerCase() ?? "";
  return CONTENT_TYPES.get(extension) ?? "application/octet-stream";
}

/**
 * The workspace-relative path a request target names, e.g. `/site/` →
 * `site/index.html`, or null when it could leave the workspace or names a
 * hidden entry such as `.env` or anything under `.git/`.
 *
 * @param {string | undefined} target The request's path and query.
 * @returns {string | null}
 */
function workspacePathOf(target) {
  if (typeof target !== "string" || !target.startsWith("/")) return null;
  const segments = target.split(/[?#]/, 1)[0].slice(1).split("/");
  if (segments.at(-1) === "") segments[segments.length - 1] = "index.html";
  const names = [];
  for (const segment of segments) {
    let name;
    try {
      name = decodeURIComponent(segment);
    } catch {
      return null;
    }
    // Rejects "", ".", "..", dotfiles, and separators smuggled in by encoding.
    if (name === "" || name.startsWith(".") || /[/\\]/.test(name) || name.includes("\0")) {
      return null;
    }
    names.push(name);
  }
  return names.join("/");
}

/**
 * Track file reads that main asks of app pages, matching each answer to its
 * request and to the page it was asked of.
 *
 * @param {{ timeoutMs?: number }} [options]
 */
function createPageFileReads({ timeoutMs = PREVIEW_READ_TIMEOUT_MS } = {}) {
  const pending = new Map(); // requestId -> { pageId, resolve, timer }

  /**
   * @param {{ id: number, send: (request: object) => void }} page
   * @param {{ conversationId: string, path: string }} request
   * @returns {Promise<{ status: number, body?: Uint8Array }>}
   */
  function read(page, request) {
    return new Promise((resolve) => {
      const requestId = randomBytes(16).toString("hex");
      const timer = setTimeout(() => {
        pending.delete(requestId);
        resolve({ status: 504 });
      }, timeoutMs);
      pending.set(requestId, { pageId: page.id, resolve, timer });
      try {
        page.send({ requestId, ...request });
      } catch {
        clearTimeout(timer);
        pending.delete(requestId);
        resolve({ status: 502 });
      }
    });
  }

  /** Settle a request with the answer `pageId` sent; other pages can't answer it. */
  function answer(pageId, result) {
    const entry = pending.get(result?.requestId);
    if (!entry || entry.pageId !== pageId) return;
    clearTimeout(entry.timer);
    pending.delete(result.requestId);
    entry.resolve({
      status: Number.isInteger(result.status) ? result.status : 502,
      ...(result.body instanceof Uint8Array ? { body: result.body } : {}),
    });
  }

  return { read, answer };
}

/**
 * The loopback server behind workspace previews. Grants are in memory, so they
 * end with the app; main revokes a window's grants when it closes.
 *
 * @param {{
 *   readFile: (grant: { owner: unknown, conversationId: string, partition: string },
 *     path: string) => Promise<{ status: number, body?: Uint8Array }>,
 *   listenHost?: string,
 * }} options
 */
function createWorkspacePreviewServer({ readFile, listenHost = "127.0.0.1" }) {
  const grants = new Map(); // token -> { owner, conversationId, partition }
  let server = null;
  let port = null;
  let listening = null;

  function listen() {
    listening ??= new Promise((resolve, reject) => {
      const created = http.createServer((request, response) => {
        void respond(request, response);
      });
      created.once("error", reject);
      created.listen(0, listenHost, () => {
        server = created;
        port = created.address().port;
        resolve();
      });
    }).catch((error) => {
      listening = null;
      throw error;
    });
    return listening;
  }

  function originOf(token) {
    return `http://p-${token}.localhost:${port}`;
  }

  /** The grant a request's `Host` header names, or undefined. */
  function grantForHost(host) {
    const match = typeof host === "string" ? PREVIEW_HOST.exec(host.toLowerCase()) : null;
    if (!match || Number(match[2]) !== port) return undefined;
    return grants.get(match[1]);
  }

  /**
   * The origin serving `conversationId`'s workspace to the Browser tabs in
   * `partition`, the storage partition of that session's views in `owner`'s window.
   */
  async function originFor(owner, conversationId, partition) {
    await listen();
    for (const [token, grant] of grants) {
      if (
        grant.owner === owner &&
        grant.conversationId === conversationId &&
        grant.partition === partition
      ) {
        return originOf(token);
      }
    }
    const token = randomBytes(16).toString("hex");
    grants.set(token, { owner, conversationId, partition });
    return originOf(token);
  }

  /** True when `url` is a preview page or resource that views in `partition` may load. */
  function isPreviewUrl(url, partition) {
    if (typeof url !== "string" || !URL.canParse(url)) return false;
    const parsed = new URL(url);
    return parsed.protocol === "http:" && grantForHost(parsed.host)?.partition === partition;
  }

  function revoke(owner) {
    for (const [token, grant] of grants) {
      if (grant.owner === owner) grants.delete(token);
    }
  }

  async function respond(request, response) {
    const send = (status, text) => {
      response.writeHead(status, {
        "Content-Type": "text/plain; charset=utf-8",
        ...RESPONSE_HEADERS,
      });
      response.end(request.method === "HEAD" ? undefined : text);
    };
    // The Host check also refuses DNS-rebound names, which can't carry the token.
    const grant = grantForHost(request.headers.host);
    if (!grant) return send(404, "Not found");
    if (request.method !== "GET" && request.method !== "HEAD") {
      response.setHeader("Allow", "GET, HEAD");
      return send(405, "Method not allowed");
    }
    const path = workspacePathOf(request.url);
    if (!path) return send(404, "Not found");
    let result;
    try {
      result = await readFile(grant, path);
    } catch {
      result = { status: 502 };
    }
    if (result?.status !== 200 || !(result.body instanceof Uint8Array)) {
      const status = result?.status === 403 || result?.status === 404 ? result.status : 502;
      return send(status, status === 502 ? "Couldn't read the file" : "Not found");
    }
    if (result.body.byteLength > MAX_PREVIEW_FILE_BYTES) return send(413, "File too large");
    response.writeHead(200, {
      "Content-Type": contentTypeFor(path),
      "Content-Length": result.body.byteLength,
      ...RESPONSE_HEADERS,
    });
    response.end(
      request.method === "HEAD"
        ? undefined
        : Buffer.from(result.body.buffer, result.body.byteOffset, result.body.byteLength),
    );
  }

  function close() {
    grants.clear();
    server?.close();
    server = null;
    port = null;
    listening = null;
  }

  return { originFor, isPreviewUrl, revoke, close };
}

module.exports = {
  createWorkspacePreviewServer,
  createPageFileReads,
  workspacePathOf,
  contentTypeFor,
  MAX_PREVIEW_FILE_BYTES,
};
