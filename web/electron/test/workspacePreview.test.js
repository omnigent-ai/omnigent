"use strict";

const { describe, it, afterEach } = require("node:test");
const assert = require("node:assert/strict");
const http = require("node:http");

const {
  createPageFileReads,
  createWorkspacePreviewServer,
  workspacePathOf,
} = require("../src/workspacePreview");

const FILES = {
  "site/index.html": "<link rel=stylesheet href=style.css><h1>Launch</h1>",
  "site/style.css": "h1 { color: rebeccapurple }",
};

/** A request to the loopback server, addressed by `host` as a browser would send it. */
function request(origin, path, { method = "GET", host = new URL(origin).host } = {}) {
  return new Promise((resolve, reject) => {
    const req = http.request(
      { host: "127.0.0.1", port: new URL(origin).port, path, method, headers: { host } },
      (res) => {
        const chunks = [];
        res.on("data", (chunk) => chunks.push(chunk));
        res.on("end", () =>
          resolve({ status: res.statusCode, headers: res.headers, body: Buffer.concat(chunks) }),
        );
      },
    );
    req.on("error", reject);
    req.end();
  });
}

let previews;
afterEach(() => previews?.close());

function startPreviews(readFile) {
  const reads = [];
  previews = createWorkspacePreviewServer({
    readFile: async (grant, path) => {
      reads.push({ conversationId: grant.conversationId, path });
      if (readFile) return readFile(path);
      return path in FILES
        ? { status: 200, body: new TextEncoder().encode(FILES[path]) }
        : { status: 404 };
    },
  });
  return { previews, reads };
}

describe("workspacePreview — serving", () => {
  it("serves a session's files from its own origin with their types and no caching", async () => {
    const { reads } = startPreviews();
    const window = {};
    const origin = await previews.originFor(window, "s1", "part-s1");
    assert.match(origin, /^http:\/\/p-[0-9a-f]{32}\.localhost:\d+$/);
    assert.equal(await previews.originFor(window, "s1", "part-s1"), origin);
    assert.notEqual(await previews.originFor(window, "s2", "part-s2"), origin);

    const css = await request(origin, "/site/style.css?v=2");
    assert.equal(css.status, 200);
    assert.equal(css.headers["content-type"], "text/css; charset=utf-8");
    assert.equal(css.headers["cache-control"], "no-store");
    assert.equal(css.headers["x-content-type-options"], "nosniff");
    assert.equal(css.body.toString(), FILES["site/style.css"]);
    const page = await request(origin, "/site/");
    assert.equal(page.headers["content-type"], "text/html; charset=utf-8");
    assert.equal(page.body.toString(), FILES["site/index.html"]);
    const head = await request(origin, "/site/index.html", { method: "HEAD" });
    assert.equal(head.status, 200);
    assert.equal(head.body.length, 0);
    assert.deepEqual(reads.slice(0, 2), [
      { conversationId: "s1", path: "site/style.css" },
      { conversationId: "s1", path: "site/index.html" },
    ]);
  });

  it("refuses other hosts, methods, hidden files and paths that leave the workspace", async () => {
    const { reads } = startPreviews();
    const origin = await previews.originFor({}, "s1", "part-s1");
    const { port } = new URL(origin);
    for (const host of [
      `localhost:${port}`,
      `p-${"0".repeat(32)}.localhost:${port}`,
      "evil.test",
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- One request at a time.
      assert.equal((await request(origin, "/site/style.css", { host })).status, 404, host);
    }
    assert.equal((await request(origin, "/site/style.css", { method: "POST" })).status, 405);
    for (const path of [
      "/../secret",
      "/%2e%2e/secret",
      "/site%2Fstyle.css",
      "/.env",
      "/.git/config",
      "/a//b",
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- One request at a time.
      assert.equal((await request(origin, path)).status, 404, path);
    }
    assert.deepEqual(reads, []);
    assert.equal((await request(origin, "/missing.css")).status, 404);
  });

  it("answers 502 when the page can't read the file, and nothing once revoked", async () => {
    const window = {};
    startPreviews(async () => {
      throw new Error("page gone");
    });
    const origin = await previews.originFor(window, "s1", "part-s1");
    assert.equal((await request(origin, "/site/index.html")).status, 502);
    assert.equal(previews.isPreviewUrl(`${origin}/site/index.html`, "part-s1"), true);
    assert.equal(previews.isPreviewUrl(`${origin}/site/index.html`, "part-s2"), false);
    assert.equal(previews.isPreviewUrl(origin.replace(/:\d+$/, ":1"), "part-s1"), false);
    previews.revoke(window);
    assert.equal(previews.isPreviewUrl(`${origin}/site/index.html`, "part-s1"), false);
    assert.equal((await request(origin, "/site/index.html")).status, 404);
  });

  it("maps request targets to workspace paths", () => {
    assert.equal(workspacePathOf("/"), "index.html");
    assert.equal(workspacePathOf("/a%20b/c.js#x"), "a b/c.js");
    assert.equal(workspacePathOf("http://example.test/a"), null);
    assert.equal(workspacePathOf("/%E0%A4%A"), null);
  });
});

describe("workspacePreview — page reads", () => {
  it("settles a read only with the asked page's answer, or times out", async () => {
    const sent = [];
    const reads = createPageFileReads({ timeoutMs: 50 });
    const pending = reads.read(
      { id: 7, send: (r) => sent.push(r) },
      { conversationId: "s1", path: "a.css" },
    );
    assert.equal(sent[0].path, "a.css");
    reads.answer(8, { requestId: sent[0].requestId, status: 200, body: new Uint8Array([1]) });
    reads.answer(7, { requestId: sent[0].requestId, status: 200, body: new Uint8Array([2]) });
    assert.deepEqual(await pending, { status: 200, body: new Uint8Array([2]) });
    const late = reads.read({ id: 7, send: () => {} }, { conversationId: "s1", path: "b.css" });
    assert.deepEqual(await late, { status: 504 });
  });
});
