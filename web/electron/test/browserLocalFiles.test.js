// Tests for local-file grants in the Browser pane (src/browserLocalFiles.js), on real
// temporary folders so symlinks and realpath behave as on a user's disk.

const { describe, it, before, after } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const {
  buildLocalFilePrompt,
  createLocalFileGrants,
  createLocalFileHandler,
  isFileUrl,
  isLocalPageUrl,
} = require("../src/browserLocalFiles");

let base; // realpath of a temp dir holding a site, a sibling folder and a "home"

function write(relative, text = relative) {
  const filePath = path.join(base, relative);
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, text);
  return filePath;
}

before(() => {
  base = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "local-files-")));
  write("site/index.html");
  write("site/about.html");
  write("site/css/style.css");
  write("site/docs/index.html");
  write("site/.env", "SECRET=1");
  write("site/.git/config");
  write("site/notes.txt");
  write("outside/secret.html");
  write("guide.pdf");
  write("home/top.html");
  write("above-home.html");
  write("site/.draft.html");
  write("home/Downloads/saved.html");
  write("tmp/scratch.html");
  write("work/.private/index.html");
  write("work/.private/data.json");
  write("work/empty/notes.txt");
  fs.symlinkSync(path.join(base, "work/.private"), path.join(base, "work/visible"));
  fs.symlinkSync(path.join(base, "home"), path.join(base, "home-link"));
  fs.symlinkSync(path.join(base, "outside/secret.html"), path.join(base, "site/escape.html"));
  fs.symlinkSync(path.join(base, "site/about.html"), path.join(base, "site/alias.html"));
});

after(() => fs.rmSync(base, { recursive: true, force: true }));

const fileUrl = (relative) => pathToFileURL(path.join(base, relative)).href;

function grants() {
  let next = 0;
  return createLocalFileGrants({
    randomId: () => `grant${++next}`,
    homeDir: () => path.join(base, "home"),
    tempDir: () => path.join(base, "tmp"),
  });
}

describe("browserLocalFiles — address checks", () => {
  it("recognizes file URLs and local page URLs only", () => {
    assert.equal(isFileUrl("file:///tmp/a.html"), true);
    assert.equal(isFileUrl(" FILE:///tmp/a.html"), true);
    assert.equal(isFileUrl("https://example.com/file:"), false);
    assert.equal(isLocalPageUrl("omnigent-local://abc/index.html"), true);
    assert.equal(isLocalPageUrl("https://omnigent-local.example/"), false);
  });

  it("opens an HTML file with its folder and a PDF on its own", async () => {
    const local = grants();
    assert.deepEqual(await local.inspect(fileUrl("site/index.html")), {
      ok: true,
      filePath: path.join(base, "site/index.html"),
      root: path.join(base, "site"),
      scope: "folder",
    });
    assert.deepEqual(await local.inspect(fileUrl("guide.pdf")), {
      ok: true,
      filePath: path.join(base, "guide.pdf"),
      root: base,
      scope: "file",
    });
  });

  it("grants only the file for a page in the home folder or a folder above it", async () => {
    assert.equal((await grants().inspect(fileUrl("home/top.html"))).scope, "file");
    assert.equal((await grants().inspect(fileUrl("above-home.html"))).scope, "file");
    const linkedHome = createLocalFileGrants({ homeDir: () => path.join(base, "home-link") });
    assert.equal((await linkedHome.inspect(fileUrl("home/top.html"))).scope, "file");
  });

  it("grants only the file for a page in Downloads or the temp folder", async () => {
    assert.equal((await grants().inspect(fileUrl("home/Downloads/saved.html"))).scope, "file");
    assert.equal((await grants().inspect(fileUrl("tmp/scratch.html"))).scope, "file");
  });

  it("grants only the file for a page directly in /tmp, whatever the temp folder is", async (t) => {
    if (process.platform === "win32") return t.skip("POSIX scratch folders");
    // On macOS the temp folder is under /var/folders, but /tmp is a link into /private.
    const filePath = path.join("/tmp", `local-files-scope-${process.pid}.html`);
    fs.writeFileSync(filePath, "<p>scratch</p>");
    try {
      // Home and temp folders outside /tmp, since this suite's fixtures live under the OS temp folder.
      const local = createLocalFileGrants({
        homeDir: () => "/omnigent-no-such-home",
        tempDir: () => "/omnigent-no-such-temp",
      });
      assert.equal((await local.inspect(pathToFileURL(filePath).href)).scope, "file");
    } finally {
      fs.rmSync(filePath, { force: true });
    }
  });

  it("grants only the file in the user's document folder, however it's named", async () => {
    const documents = path.join(base, "OneDrive", "Documents");
    fs.mkdirSync(documents, { recursive: true });
    fs.writeFileSync(path.join(documents, "memo.html"), "<p>memo</p>");
    const local = createLocalFileGrants({
      homeDir: () => path.join(base, "home"),
      tempDir: () => path.join(base, "tmp"),
      userFolder: (name) => (name === "documents" ? documents : null),
    });
    assert.equal((await local.inspect(fileUrl("OneDrive/Documents/memo.html"))).scope, "file");
    assert.equal(
      (await grants().inspect(fileUrl("OneDrive/Documents/memo.html"))).scope,
      "folder",
      "without the user's folder the file's folder is an ordinary one",
    );
  });

  it("refuses hidden files and pages in hidden folders, even through a symlink", async () => {
    const local = grants();
    const hidden = ["site/.draft.html", "work/.private/index.html", "work/visible/index.html"];
    const results = await Promise.all(hidden.map((relative) => local.inspect(fileUrl(relative))));
    results.forEach((result, index) =>
      assert.match(result.error, /Hidden files and folders/, hidden[index]),
    );
  });

  it("opens a folder's index page", async () => {
    const local = grants();
    assert.equal(
      (await local.inspect(fileUrl("site/docs"))).filePath,
      path.join(base, "site/docs/index.html"),
    );
    assert.match((await local.inspect(fileUrl("work/empty"))).error, /File not found/);
  });

  it("refuses other hosts, other file types and missing files", async () => {
    const local = grants();
    assert.match(
      (await local.inspect("file://server.example/share/index.html")).error,
      /Only files on this computer/,
    );
    assert.match((await local.inspect(fileUrl("site/notes.txt"))).error, /Only HTML and PDF/);
    assert.match((await local.inspect(fileUrl("site/missing.html"))).error, /File not found/);
    assert.equal(
      (await local.inspect("file://localhost" + new URL(fileUrl("guide.pdf")).pathname)).ok,
      true,
    );
  });

  it("names the file, its reach, and the agent's access in the confirmation", () => {
    const folder = buildLocalFilePrompt({
      filePath: "/work/site/index.html",
      root: "/work/site",
      scope: "folder",
    });
    assert.equal(folder.message, 'Open "index.html" in the Browser pane?');
    assert.match(folder.detail, /\/work\/site\/index\.html/);
    assert.match(folder.detail, /this folder and its subfolders[^\n]*:\n\/work\/site/);
    assert.match(folder.detail, /the agent working in them, can read/);
    assert.match(folder.detail, /Hidden files and folders are never shown/);
    assert.match(
      folder.detail,
      /scripts can read any file in this folder and its subfolders that isn't hidden, and send it over the network/,
    );
    const file = buildLocalFilePrompt({
      filePath: "/work/guide.pdf",
      root: "/work",
      scope: "file",
    });
    assert.match(file.detail, /only this file/);
    assert.doesNotMatch(file.detail, /subfolders/);
    const fromAgent = buildLocalFilePrompt({
      filePath: "/work/guide.pdf",
      root: "/work",
      scope: "file",
      requestedBy: "agent",
    });
    assert.equal(
      fromAgent.message,
      'The agent wants to open "guide.pdf" in the Browser pane. Allow it?',
    );
  });
});

describe("browserLocalFiles — serving a grant", () => {
  async function siteGrant() {
    const local = grants();
    const grant = local.add("p1", await local.inspect(fileUrl("site/index.html")));
    const at = (relative) => `omnigent-local://${grant.id}/${relative}`;
    return { local, grant, at };
  }

  it("serves files and subfolders of the approved folder", async () => {
    const { local, at } = await siteGrant();
    assert.deepEqual(await local.resolveRequest("p1", at("css/style.css")), {
      ok: true,
      filePath: path.join(base, "site/css/style.css"),
    });
    assert.deepEqual(await local.resolveRequest("p1", at("docs/")), {
      ok: true,
      filePath: path.join(base, "site/docs/index.html"),
    });
    assert.deepEqual(await local.resolveRequest("p1", at("alias.html")), {
      ok: true,
      filePath: path.join(base, "site/about.html"),
    });
  });

  it("refuses hidden files, escapes, symlinks out and other partitions", async () => {
    const { local, at } = await siteGrant();
    const refused = [
      ".env",
      ".git/config",
      "%2Egit/config",
      "css/%2E%2E/%2E%2E/outside/secret.html",
      "css%2F..%2F..%2Foutside%2Fsecret.html",
      "escape.html",
      "missing.html",
    ];
    const results = await Promise.all(
      refused.map((relative) => local.resolveRequest("p1", at(relative))),
    );
    results.forEach((resolved, index) => assert.equal(resolved.ok, false, refused[index]));
    assert.deepEqual(await local.resolveRequest("p1", at("%00index.html")), {
      ok: false,
      status: 400,
    });
    // An encoded slash names another path once decoded, so it is refused even in scope. An
    // encoded backslash is refused only where it is a separator; elsewhere it's a missing file.
    const encoded = [
      ["css%2Fstyle.css", 400],
      ["css%5Cstyle.css", path.sep === "\\" ? 400 : 404],
    ];
    const encodedResults = await Promise.all(
      encoded.map(([name]) => local.resolveRequest("p1", at(name))),
    );
    encodedResults.forEach((result, index) =>
      assert.deepEqual(result, { ok: false, status: encoded[index][1] }, encoded[index][0]),
    );
    // Ordinary escapes still name the file they encode.
    write("site/50% off.html", "<p>percent</p>");
    assert.equal((await local.resolveRequest("p1", at("50%25%20off.html"))).ok, true);
    assert.equal((await local.resolveRequest("p2", at("index.html"))).ok, false);
    assert.equal(
      (await local.resolveRequest("p1", "omnigent-local://unknown/index.html")).ok,
      false,
    );
  });

  it("round-trips a file whose name has a backslash, where it is a filename character", async (t) => {
    if (process.platform === "win32") return t.skip("a backslash is a separator on Windows");
    const filePath = write("backslash/a\\b.html", "<p>backslash</p>");
    const local = grants();
    const inspected = await local.inspect(pathToFileURL(filePath).href);
    assert.equal(inspected.ok, true);
    const grant = local.add("p1", inspected);
    const url = local.pageUrl(grant, filePath);
    assert.equal(url, `omnigent-local://${grant.id}/a%5Cb.html`);
    assert.deepEqual(await local.resolveRequest("p1", url), { ok: true, filePath });
    assert.equal(local.displayUrl("p1", url), pathToFileURL(filePath).href);
    const handle = createLocalFileHandler({
      resolveRequest: (requested) => local.resolveRequest("p1", requested),
      fetchFile: async () => new Response(fs.readFileSync(filePath)),
    });
    const response = await handle(new Request(url));
    assert.equal(response.status, 200);
    assert.equal(await response.text(), "<p>backslash</p>");
  });

  it("serves only the approved file for a file-scoped grant", async () => {
    const local = grants();
    const grant = local.add("p1", await local.inspect(fileUrl("guide.pdf")));
    const pageUrl = local.pageUrl(grant, path.join(base, "guide.pdf"));
    assert.equal(pageUrl, `omnigent-local://${grant.id}/guide.pdf`);
    assert.equal((await local.resolveRequest("p1", pageUrl)).ok, true);
    assert.equal(
      (await local.resolveRequest("p1", `omnigent-local://${grant.id}/site/index.html`)).ok,
      false,
    );
    assert.equal(local.find("p1", path.join(base, "site/index.html")), null);
    assert.equal(local.displayUrl("p1", pageUrl), fileUrl("guide.pdf"));
    assert.equal(local.displayUrl("p1", `omnigent-local://${grant.id}/home/top.html`), null);
  });

  it("finds a covering grant, and maps page URLs back to file URLs", async () => {
    const { local, grant, at } = await siteGrant();
    assert.equal(local.find("p1", path.join(base, "site/docs/index.html")), grant);
    assert.equal(local.find("p1", path.join(base, "site/.env")), null);
    assert.equal(local.find("p2", path.join(base, "site/index.html")), null);
    assert.equal(local.allows("p1", at("about.html")), true);
    assert.equal(local.allows("p2", at("about.html")), false);
    assert.equal(
      local.pageUrl(grant, path.join(base, "site/docs/a b.html")),
      `omnigent-local://${grant.id}/docs/a%20b.html`,
    );
    assert.equal(
      local.displayUrl("p1", at("docs/a%20b.html?q=1#top")),
      `${fileUrl("site/docs/a b.html")}?q=1#top`,
    );
    assert.equal(
      local.pageUrl(grant, path.join(base, "site/index.html"), { search: "?q=1", hash: "#top" }),
      `omnigent-local://${grant.id}/index.html?q=1#top`,
    );
    assert.equal(local.displayUrl("p1", at("bad%E0%A4%A.html")), null);
    assert.equal(local.displayUrl("p1", at("css%2F..%2F..%2Foutside%2Fsecret.html")), null);
    assert.equal(local.displayUrl("p1", at(".env")), null);
    assert.equal(local.displayUrl("p1", at("%00index.html")), null);
    // A folder address the bar shows opens that folder's index page again.
    const folder = local.displayUrl("p1", at("docs/"));
    assert.equal(folder, `${fileUrl("site/docs")}/`);
    assert.equal((await local.inspect(folder)).filePath, path.join(base, "site/docs/index.html"));
    assert.equal(local.displayUrl("p1", "https://example.com/"), null);
    assert.equal(local.displayUrl("p2", at("about.html")), null);
  });
});

describe("browserLocalFiles — protocol handler", () => {
  const pagePath = "/work/site/index.html";
  function handler({ resolved = { ok: true, filePath: pagePath }, fetchFile } = {}) {
    const calls = { resolved: [], fetched: [], warnings: [] };
    const handle = createLocalFileHandler({
      resolveRequest: async (url) => {
        calls.resolved.push(url);
        return resolved;
      },
      fetchFile:
        fetchFile ??
        (async (url, init) => {
          calls.fetched.push({ url, range: init.headers.get("range") });
          return new Response("<p>page</p>", {
            status: init.headers.get("range") ? 206 : 200,
            headers: { "content-type": "text/html" },
          });
        }),
      warn: (message) => calls.warnings.push(message),
    });
    return { handle, calls };
  }
  const request = (init) => new Request("omnigent-local://grant1/index.html", init);

  it("serves a resolved file uncached, forwarding a range", async () => {
    const { handle, calls } = handler();
    const response = await handle(request());
    assert.equal(response.status, 200);
    assert.equal(await response.text(), "<p>page</p>");
    assert.equal(response.headers.get("cache-control"), "no-store");
    assert.equal(response.headers.get("content-type"), "text/html");
    assert.deepEqual(calls.resolved, ["omnigent-local://grant1/index.html"]);
    assert.deepEqual(calls.fetched, [{ url: pathToFileURL(pagePath).href, range: null }]);
    const ranged = await handle(request({ headers: { range: "bytes=0-3" } }));
    assert.equal(ranged.status, 206);
    assert.equal(calls.fetched[1].range, "bytes=0-3");
  });

  it("answers HEAD without a body", async () => {
    let cancelled = false;
    const body = new ReadableStream({ cancel: () => (cancelled = true) });
    const { handle } = handler({ fetchFile: async () => new Response(body) });
    const response = await handle(request({ method: "HEAD" }));
    assert.equal(response.status, 200);
    assert.equal(response.body, null);
    assert.equal(cancelled, true);
  });

  it("refuses other methods, unresolved files and failed reads", async () => {
    const { handle, calls } = handler();
    assert.equal((await handle(request({ method: "POST", body: "x" }))).status, 405);
    assert.deepEqual(calls.resolved, [], "a refused method reads nothing");
    const refused = await Promise.all(
      [400, 404].map((status) => handler({ resolved: { ok: false, status } }).handle(request())),
    );
    assert.deepEqual(
      refused.map((response) => response.status),
      [400, 404],
    );
    const failing = handler({
      fetchFile: async () => {
        throw new Error("EACCES");
      },
    });
    assert.equal((await failing.handle(request())).status, 404);
    assert.match(failing.calls.warnings[0], /EACCES/);
  });
});
