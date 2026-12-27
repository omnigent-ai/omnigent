// Tests for src/macChromeSignIns.js, run with `node --test`: Copy from my Chrome
// into the Mac Chrome (a real sqlite cookie jar, a fake DevTools connection), the
// headed sign-in window's lifecycle, and Reset.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { EventEmitter } = require("node:events");
const { execFileSync } = require("node:child_process");

const store = require("../src/chromeCookieStore");
const {
  DEFAULT_SIGN_IN_URL,
  MacChromeSignInWindow,
  copyDomains,
  copySignInsToMacChrome,
  devtoolsCookie,
  previewCopySignInsToMacChrome,
} = require("../src/macChromeSignIns");

const hasSqlite3 = (() => {
  try {
    execFileSync("/usr/bin/sqlite3", ["-json", ":memory:", "SELECT 1"], { stdio: "ignore" });
    return true;
  } catch {
    return false;
  }
})();

const PASSWORD = "test-password";
const KEY = store.deriveMacKey(PASSWORD);

function encrypt(plaintext) {
  const cipher = crypto.createCipheriv("aes-128-cbc", KEY, Buffer.alloc(16, 0x20));
  return Buffer.concat([Buffer.from("v10"), cipher.update(plaintext), cipher.final()]);
}

const chromeTime = (unixSeconds) => Math.round((unixSeconds + 11644473600) * 1e6);

/** An everyday Chrome root with one profile, "Work", holding `cookies` ([hostKey, name, value, secure]). */
function everydayChrome(cookies) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "omnigent-mac-copy-"));
  fs.mkdirSync(path.join(root, "Profile 1"));
  fs.writeFileSync(
    path.join(root, "Local State"),
    JSON.stringify({
      profile: { last_used: "Profile 1", info_cache: { "Profile 1": { name: "Work" } } },
    }),
  );
  const rows = cookies.map(
    ([hostKey, name, value, secure]) =>
      `INSERT INTO cookies (host_key, name, path, encrypted_value, expires_utc, is_secure, is_httponly, samesite)
        VALUES ('${hostKey}', '${name}', '/', X'${encrypt(Buffer.from(value)).toString("hex")}',
          ${chromeTime(1_900_000_000)}, ${secure ? 1 : 0}, 1, ${secure ? 0 : 1});`,
  );
  execFileSync("/usr/bin/sqlite3", [path.join(root, "Profile 1", "Cookies")], {
    input: [
      `CREATE TABLE cookies (
        host_key TEXT NOT NULL, name TEXT NOT NULL, path TEXT NOT NULL,
        value TEXT NOT NULL DEFAULT '', encrypted_value BLOB NOT NULL DEFAULT X'',
        expires_utc INTEGER NOT NULL DEFAULT 0, is_secure INTEGER NOT NULL DEFAULT 0,
        is_httponly INTEGER NOT NULL DEFAULT 0, samesite INTEGER NOT NULL DEFAULT -1
      );`,
      ...rows,
    ].join("\n"),
  });
  return root;
}

/** A DevTools connection holding a cookie jar; `refuse(name)` makes Chrome drop that cookie. */
function cookieChrome({ refuseBatches = false } = {}) {
  const jar = [];
  const refused = new Set();
  const calls = [];
  return {
    jar,
    calls,
    refuse: (name) => refused.add(name),
    async send(method, params) {
      calls.push({ method, params });
      if (method === "Storage.setCookies") {
        if (refuseBatches && params.cookies.length > 1) throw new Error("Invalid cookie fields");
        for (const cookie of params.cookies) {
          if (refused.has(cookie.name)) continue;
          const domain = cookie.domain ?? new URL(cookie.url).hostname;
          jar.push({ domain, name: cookie.name, path: cookie.path, value: cookie.value });
        }
        return {};
      }
      if (method === "Storage.getCookies") return { cookies: jar };
      return {};
    },
  };
}

describe("macChromeSignIns copy", { skip: !hasSqlite3 }, () => {
  it("adds the chosen sites' cookies with Storage.setCookies and reports what Chrome kept", async () => {
    const root = everydayChrome([
      [".example.com", "SID", "sid-value", true],
      ["app.example.com", "host", "host-value", false],
      [".other.test", "OTHER", "other-value", true],
      [".unrelated.test", "nope", "x", true],
    ]);
    const chrome = cookieChrome();
    chrome.refuse("OTHER");
    try {
      const result = await copySignInsToMacChrome({
        domains: ["Example.com", "other.test", "missing.test"],
        connect: async () => chrome,
        rootDir: root,
        readPassword: async () => PASSWORD,
        confirm: async () => true,
      });
      assert.equal(result.status, "ok");
      assert.equal(result.source_profile, "Work");
      assert.deepEqual(result.domains, ["example.com", "other.test", "missing.test"]);
      assert.deepEqual(result.domains_copied, ["example.com"]);
      assert.deepEqual(result.domains_without_cookies, ["missing.test"]);
      assert.deepEqual(result.domains_rejected, ["other.test"]);
      assert.equal(result.copied, 2);
      assert.deepEqual(
        chrome.jar.map((cookie) => [cookie.domain, cookie.name, cookie.value]).sort(),
        [
          [".example.com", "SID", "sid-value"],
          ["app.example.com", "host", "host-value"],
        ],
      );
      // Never a cookie of an unasked site.
      assert.ok(!JSON.stringify(chrome.calls).includes("unrelated"));
      assert.deepEqual(
        chrome.calls.map((call) => call.method),
        ["Storage.setCookies", "Storage.getCookies"],
      );
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  it("brings every site's cookies over when all are asked for, confirming main's own count", async () => {
    const root = everydayChrome([
      [".example.com", "SID", "sid-value", true],
      ["app.example.com", "host", "host-value", false],
      [".other.test", "OTHER", "other-value", true],
    ]);
    const chrome = cookieChrome();
    const asked = [];
    try {
      const result = await copySignInsToMacChrome({
        all: true,
        // Ignored for every site, even a list the renderer made up.
        domains: ["unrelated.test"],
        connect: async () => chrome,
        rootDir: root,
        readPassword: async () => PASSWORD,
        confirm: async (request) => {
          asked.push(request);
          return true;
        },
      });
      assert.deepEqual(asked[0].requested, null);
      assert.equal(asked[0].cookieCount, 3);
      assert.deepEqual(result.domains, ["app.example.com", "example.com", "other.test"]);
      assert.equal(result.copied, 3);
      assert.deepEqual(result.domains_copied, ["app.example.com", "example.com", "other.test"]);
      assert.equal(chrome.jar.length, 3);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  it("reports totals for every site, naming a page of them", async () => {
    const root = everydayChrome(
      Array.from({ length: 80 }, (_, index) => [`site${index}.example`, "sid", `v${index}`, true]),
    );
    try {
      const result = await copySignInsToMacChrome({
        all: true,
        connect: async () => cookieChrome(),
        rootDir: root,
        readPassword: async () => PASSWORD,
        confirm: async () => true,
      });
      assert.deepEqual(
        [result.copied, result.sites_total, result.sites_copied_total],
        [80, 80, 80],
      );
      assert.equal(result.domains.length, 50);
      assert.equal(result.domains_copied.length, 50);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  it("copies a parent domain's cookies for a subdomain, as the host does", async () => {
    const root = everydayChrome([
      [".google.com", "SID", "sid", true],
      ["mail.google.com", "OSID", "osid", true],
      ["accounts.google.com", "LSID", "lsid", true],
      [".com", "TLD", "never", true],
    ]);
    const chrome = cookieChrome();
    try {
      const result = await copySignInsToMacChrome({
        domains: ["mail.google.com"],
        connect: async () => chrome,
        rootDir: root,
        readPassword: async () => PASSWORD,
        confirm: async () => true,
      });
      assert.equal(result.copied, 2);
      assert.deepEqual(result.domains_copied, ["mail.google.com"]);
      assert.deepEqual(chrome.jar.map((cookie) => cookie.name).sort(), ["OSID", "SID"]);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  it("counts one cookie for every listed site it applies to", async () => {
    const root = everydayChrome([[".example.com", "SID", "sid", true]]);
    const chrome = cookieChrome();
    try {
      const result = await copySignInsToMacChrome({
        domains: ["a.example.com", "b.example.com"],
        connect: async () => chrome,
        rootDir: root,
        readPassword: async () => PASSWORD,
        confirm: async () => true,
      });
      assert.equal(result.copied, 1);
      assert.deepEqual(result.domains_copied, ["a.example.com", "b.example.com"]);
      assert.deepEqual(result.domains_without_cookies, []);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  it("asks main's own question with main's own counts, and copies nothing on a no", async () => {
    const root = everydayChrome([
      [".example.com", "A", "a", true],
      ["app.example.com", "B", "b", true],
    ]);
    const chrome = cookieChrome();
    const asked = [];
    let keychain = false;
    try {
      const result = await copySignInsToMacChrome({
        domains: ["example.com"],
        connect: async () => chrome,
        rootDir: root,
        readPassword: async () => {
          keychain = true;
          return PASSWORD;
        },
        confirm: async (request) => {
          asked.push(request);
          return false;
        },
      });
      assert.deepEqual(asked, [
        {
          sites: [{ domain: "example.com", count: 2 }],
          requested: 1,
          profileName: "Work",
          cookieCount: 2,
        },
      ]);
      assert.equal(result.status, "refused");
      assert.equal(result.reason, "declined");
      // A no says nothing of which sites had cookies.
      assert.deepEqual(result.domains, []);
      assert.deepEqual(result.domains_without_cookies, []);
      assert.equal(result.source_profile, undefined);
      assert.equal(keychain, false);
      assert.deepEqual(chrome.calls, []);
      // Asked even when no site has cookies, and that no looks the same.
      const none = await copySignInsToMacChrome({
        domains: ["nothing.example"],
        connect: async () => chrome,
        rootDir: root,
        confirm: async (request) => {
          asked.push(request);
          return false;
        },
      });
      assert.equal(asked.at(-1).cookieCount, 0);
      assert.deepEqual(
        [none.status, none.reason, none.domains_without_cookies],
        ["refused", "declined", []],
      );
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  it("names only the sites that have cookies, so decoys can't hide the real ones", async () => {
    const root = everydayChrome([
      [".bank.example", "S", "s", true],
      [".bank.example", "T", "t", true],
      [".mail.example", "M", "m", true],
    ]);
    const asked = [];
    try {
      const decoys = Array.from({ length: 8 }, (_, index) => `decoy${index}.example`);
      await copySignInsToMacChrome({
        domains: [...decoys, "bank.example", "mail.example"],
        connect: async () => cookieChrome(),
        rootDir: root,
        readPassword: async () => PASSWORD,
        confirm: async (request) => {
          asked.push(request);
          return false;
        },
      });
      assert.deepEqual(asked[0].sites, [
        { domain: "bank.example", count: 2 },
        { domain: "mail.example", count: 1 },
      ]);
      assert.equal(asked[0].requested, 10);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  it("retries one cookie at a time when Chrome refuses the batch", async () => {
    const root = everydayChrome([
      [".example.com", "A", "a", true],
      [".example.com", "B", "b", true],
    ]);
    const chrome = cookieChrome({ refuseBatches: true });
    try {
      const result = await copySignInsToMacChrome({
        domains: ["example.com"],
        connect: async () => chrome,
        rootDir: root,
        readPassword: async () => PASSWORD,
        confirm: async () => true,
      });
      assert.equal(result.copied, 2);
      assert.equal(chrome.calls.filter((call) => call.method === "Storage.setCookies").length, 3);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  it("copies nothing while the sign-in window is open, or once the Keychain says no", async () => {
    const root = everydayChrome([[".example.com", "A", "a", true]]);
    try {
      // The sign-in window first: Chrome is refused before the Keychain is asked.
      let askedKeychain = false;
      const busy = await copySignInsToMacChrome({
        domains: ["example.com"],
        connect: async () => {
          throw Object.assign(new Error("Signing in"), { reason: "signing_in" });
        },
        rootDir: root,
        readPassword: async () => {
          askedKeychain = true;
          return PASSWORD;
        },
        confirm: async () => true,
      });
      assert.equal(busy.status, "busy");
      assert.match(busy.error, /Finish signing in/);
      assert.equal(askedKeychain, false);
      const chrome = cookieChrome();
      const denied = await copySignInsToMacChrome({
        domains: ["example.com"],
        connect: async () => chrome,
        rootDir: root,
        readPassword: async () => {
          throw new Error("denied");
        },
        confirm: async () => true,
      });
      assert.deepEqual([denied.status, denied.reason], ["refused", "keychain_denied"]);
      assert.deepEqual(chrome.calls, []);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });
});

describe("macChromeSignIns copy checks", () => {
  it("takes only site names, at most fifty, by the host's rules", () => {
    assert.deepEqual(copyDomains(["A.example.com", "a.example.com"]), {
      domains: ["a.example.com"],
    });
    assert.deepEqual(copyDomains(["bücher.example"]), { domains: ["xn--bcher-kva.example"] });
    assert.deepEqual(copyDomains(["localhost", "10.0.0.1"]), {
      domains: ["localhost", "10.0.0.1"],
    });
    for (const refused of [
      ["https://example.com/path"],
      ["*.example.com"],
      ["example.com:443"],
      ["com"],
      ["co.uk"],
      ["github.io"],
      ["herokuapp.com"],
      ["10.0.0"],
      [],
      Array.from({ length: 51 }, (_, index) => `s${index}.test`),
    ]) {
      assert.ok(copyDomains(refused).error, JSON.stringify(refused));
    }
  });

  it("refuses a copy of a shared suffix, or with no everyday Chrome, before reading any cookie", async () => {
    let read = false;
    const result = await copySignInsToMacChrome({
      domains: ["example.com", "co.uk"],
      connect: async () => cookieChrome(),
      fsImpl: {
        ...fs,
        promises: {
          ...fs.promises,
          readFile: async () => {
            read = true;
            throw new Error("not reached");
          },
        },
      },
    });
    assert.equal(result.status, "invalid");
    assert.match(result.error, /co\.uk is shared by many sites/);
    assert.equal(read, false);
    // With no everyday Chrome there's nothing to read, for the copy or its preview.
    const empty = fs.mkdtempSync(path.join(os.tmpdir(), "omnigent-mac-nochrome-"));
    try {
      const copy = await copySignInsToMacChrome({
        domains: ["example.com"],
        connect: async () => cookieChrome(),
        rootDir: empty,
      });
      const preview = await previewCopySignInsToMacChrome({
        domains: ["example.com"],
        rootDir: empty,
      });
      assert.deepEqual(
        [copy.status, copy.reason, preview.reason],
        ["refused", "no_source", "no_source"],
      );
    } finally {
      fs.rmSync(empty, { recursive: true, force: true });
    }
  });

  it("sets host-only cookies by url and domain cookies by domain", () => {
    const row = (hostKey, secure) => ({
      hostKey,
      name: "n",
      path: "/",
      secure,
      httpOnly: true,
      sameSite: 2,
      expiresUtc: chromeTime(1_900_000_000),
    });
    assert.deepEqual(devtoolsCookie(row(".example.com", true), "v"), {
      name: "n",
      value: "v",
      path: "/",
      secure: true,
      httpOnly: true,
      domain: ".example.com",
      sameSite: "Strict",
      expires: 1_900_000_000,
    });
    assert.equal(devtoolsCookie(row("app.example.com", false), "v").url, "http://app.example.com/");
  });
});

/** A Mac Chrome owner whose headed relaunch hands back `connection`, which closes as Chrome stops. */
function fakeOwner() {
  const connection = new EventEmitter();
  connection.closed = false;
  const owner = {
    connection,
    headedAt: [],
    stops: [],
    async signInHeaded(url) {
      owner.headedAt.push(url);
      return connection;
    },
    async stop(reason) {
      owner.stops.push(reason);
      connection.closed = true;
      connection.emit("close", reason);
    },
  };
  return owner;
}

describe("macChromeSignIns window", () => {
  it("opens headed at the start page and ends once the window's Chrome stops", async () => {
    const owner = fakeOwner();
    const window = new MacChromeSignInWindow({
      owner,
      now: () => new Date("2026-12-18T00:00:00Z"),
    });
    let viewersClosed = false;
    const started = await window.start("https://sso.example.com/", {
      beforeStop: () => {
        viewersClosed = true;
      },
    });
    assert.equal(started.status, "started");
    assert.equal(started.close_when_done, true);
    assert.equal(viewersClosed, true);
    assert.deepEqual(owner.headedAt, ["https://sso.example.com/"]);
    assert.equal(window.status().status, "running");
    assert.equal((await window.start("https://other.example/")).status, "already_running");

    // The owner stops Chrome itself once the window's last page closes.
    owner.connection.emit("close", "signed_in");
    assert.deepEqual(window.status(), {
      status: "idle",
      sign_in_available: true,
      copy_sign_ins_available: true,
      setup_completed_at: "2026-12-18T00:00:00.000Z",
    });
  });

  it("cancels back to headless, and opens an http(s) page or else the default", async () => {
    const owner = fakeOwner();
    const window = new MacChromeSignInWindow({ owner });
    await window.start("javascript:alert(1)");
    assert.deepEqual(owner.headedAt, [DEFAULT_SIGN_IN_URL]);
    assert.deepEqual(await window.cancel(), { status: "ok" });
    assert.deepEqual(owner.stops, ["sign_in_cancelled"]);
    assert.equal(window.status().status, "idle");
    assert.equal(window.status().setup_completed_at, undefined);
    // The pane's own page can be plain http, as a host takes it.
    await window.start("http://intranet.example/login");
    assert.equal(owner.headedAt.at(-1), "http://intranet.example/login");
  });

  it("closes a window cancelled while it was opening", async () => {
    const owner = fakeOwner();
    let opened;
    owner.signInHeaded = (url) =>
      new Promise((resolve) => {
        owner.headedAt.push(url);
        opened = () => resolve(owner.connection);
      });
    const window = new MacChromeSignInWindow({ owner });
    const starting = window.start("https://sso.example.com/");
    assert.deepEqual(await window.cancel(), { status: "ok" });
    opened();
    assert.equal((await starting).status, "cancelled");
    // Stopped by the cancel, and again once the late window had opened.
    assert.deepEqual(owner.stops, ["sign_in_cancelled", "sign_in_cancelled"]);
    assert.equal(window.status().status, "idle");
  });

  it("isn't left running when telling viewers fails, or when the window doesn't open", async () => {
    const owner = fakeOwner();
    const window = new MacChromeSignInWindow({ owner });
    const result = await window.start("https://sso.example.com/", {
      beforeStop: () => {
        throw new Error("viewer gone");
      },
    });
    assert.equal(result.status, "error");
    assert.equal(window.status().status, "failed");
    assert.equal((await window.start("https://sso.example.com/")).status, "started");
    await window.cancel();
    // A window that didn't open fails the same way.
    owner.signInHeaded = async () => {
      throw new Error("Google Chrome isn't installed");
    };
    assert.equal((await window.start()).status, "error");
    assert.equal(window.status().status, "failed");
  });
});
