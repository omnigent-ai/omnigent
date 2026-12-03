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

  it("grants only the file for a page directly in the home folder", async () => {
    const inspected = await grants().inspect(fileUrl("home/top.html"));
    assert.equal(inspected.scope, "file");
  });

  it("refuses other hosts, other file types and missing files", async () => {
    const local = grants();
    assert.match(
      (await local.inspect("file://server.example/share/index.html")).error,
      /Only files on this computer/,
    );
    assert.match((await local.inspect(fileUrl("site/notes.txt"))).error, /Only HTML and PDF/);
    assert.match((await local.inspect(fileUrl("site/missing.html"))).error, /File not found/);
    assert.match((await local.inspect(fileUrl("site"))).error, /Only HTML and PDF/);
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
    const file = buildLocalFilePrompt({
      filePath: "/work/guide.pdf",
      root: "/work",
      scope: "file",
    });
    assert.match(file.detail, /only this file/);
    assert.doesNotMatch(file.detail, /subfolders/);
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
    assert.equal((await local.resolveRequest("p2", at("index.html"))).ok, false);
    assert.equal(
      (await local.resolveRequest("p1", "omnigent-local://unknown/index.html")).ok,
      false,
    );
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
    assert.equal(local.displayUrl("p1", "https://example.com/"), null);
    assert.equal(local.displayUrl("p2", at("about.html")), null);
  });
});
