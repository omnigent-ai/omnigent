// Tests for the pure helpers in src/omnigent_cli.js, run with `node --test`
// (no extra deps). Most spawning functions need a real binary and are covered by
// the manual verification flow; here we test path resolution order, server-URL
// matching, status parsing, and runCli's failure classification — the logic that
// decides "is this machine connected to server X?" and "which omnigent binary do we run?".

const { describe, it, mock, afterEach } = require("node:test");
const assert = require("node:assert/strict");
const { execFileSync } = require("child_process");
const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");

const {
  normalizeServerUrl,
  isLoopbackServer,
  sameLoopbackServer,
  parseLocalServerPidfile,
  localServerHealthy,
  loopbackListenerUids,
  reusedServerListenerIsOurs,
  candidatePaths,
  resolveCliPath,
  cliCommandParts,
  runCli,
  parseJsonLoose,
  matchesServer,
  parseDaemonRecord,
  daemonServerUrl,
  getHostConnectionFast,
  probeServerAuth,
  probeHostTunnel,
  hostRoutingEnabled,
  localHostId,
  readLocalHostId,
  liveDaemonRecordFor,
} = require("../src/omnigent_cli");
const { isHostThisMachine } = require("../src/hostIdentity");

describe("cliCommandParts", () => {
  it("keeps plain CLI paths bare and adds fixed isaac argv without a shell", () => {
    assert.deepEqual(cliCommandParts("/bin/omnigent"), {
      executable: "/bin/omnigent",
      prefixArgs: [],
      displayName: "omnigent",
    });
    assert.deepEqual(
      cliCommandParts({
        executable: "/usr/local/bin/isaac",
        prefixArgs: ["omni"],
        displayName: "isaac omni",
      }),
      {
        executable: "/usr/local/bin/isaac",
        prefixArgs: ["omni"],
        displayName: "isaac omni",
      },
    );
  });

  it("rejects malformed descriptors", () => {
    assert.throws(() => cliCommandParts(null));
    assert.throws(() => cliCommandParts({ executable: "", prefixArgs: ["omni"] }));
    assert.throws(() => cliCommandParts({ executable: "/bin/isaac", prefixArgs: "omni" }));
  });
});

describe("runCli", () => {
  const nodeScript = (source) => ({ executable: process.execPath, prefixArgs: ["-e", source] });

  it("resolves a clean exit with its output and no failure", async () => {
    assert.deepEqual(await runCli(nodeScript('process.stdout.write("hi")'), []), {
      code: 0,
      stdout: "hi",
      stderr: "",
    });
  });

  it("keeps the exit code and adds the process-level failure", async () => {
    const res = await runCli(nodeScript('console.error("SECRET"); process.exit(4)'), []);
    assert.equal(res.code, 4);
    assert.deepEqual(res.failure, { kind: "exited", exitCode: 4 });
  });

  it(
    "keeps the timeout diagnosis when the child answers the kill with an exit code",
    { skip: process.platform === "win32" && "POSIX signals", timeout: 10000 },
    async () => {
      const trapsSigterm = path.join(__dirname, "fixtures", "traps-sigterm.sh");
      const res = await runCli({ executable: "/bin/sh", prefixArgs: [trapsSigterm] }, [], {
        timeoutMs: 1000,
      });
      assert.equal(res.code, 7);
      assert.deepEqual(res.failure, { kind: "timed-out", exitCode: 7 });
    },
  );

  it("kills the child when its signal aborts", { timeout: 10000 }, async () => {
    const readyFile = path.join(os.tmpdir(), `runcli-ready-${process.pid}-${Date.now()}`);
    const controller = new AbortController();
    const pending = runCli(
      nodeScript(
        'require("fs").writeFileSync(process.argv[1], String(process.pid)); setTimeout(() => {}, 60000);',
      ),
      [readyFile],
      { signal: controller.signal },
    );
    try {
      await new Promise((resolve, reject) => {
        const deadline = Date.now() + 5000;
        const timer = setInterval(() => {
          if (fs.existsSync(readyFile)) {
            clearInterval(timer);
            resolve();
          } else if (Date.now() > deadline) {
            clearInterval(timer);
            reject(new Error("the child never started"));
          }
        }, 25);
      });
      const started = Date.now();
      controller.abort();
      const res = await pending;
      assert.notEqual(res.code, 0);
      const pid = Number(fs.readFileSync(readyFile, "utf8"));
      // An unreaped zombie still answers signal 0, so ask `ps` for the process state.
      const state = (() => {
        try {
          return execFileSync("ps", ["-o", "stat=", "-p", String(pid)])
            .toString()
            .trim();
        } catch {
          return "";
        }
      })();
      assert.ok(state === "" || state.startsWith("Z"), `the child is still running (${state})`);
      assert.ok(Date.now() - started < 5000, "the abort ended the run before its 60s sleep");
    } finally {
      // A child that never reported ready must not outlive a failed test.
      controller.abort();
      fs.rmSync(readyFile, { force: true });
    }
  });

  it("does not mistake execFile's maxBuffer kill for a timeout", async () => {
    // 2 MiB of stdout overflows execFile's default 1 MiB maxBuffer.
    const res = await runCli(nodeScript('process.stdout.write("x".repeat(2 * 1024 * 1024))'), []);
    assert.equal(res.code, 1);
    assert.deepEqual(res.failure, { kind: "failed" });
  });

  it("still reports code 1 for a spawn failure, now classified", async () => {
    const missing = path.join(os.tmpdir(), "omnigent-no-such-cli", "omnigent");
    const res = await runCli(missing, ["--version"]);
    assert.equal(res.code, 1);
    assert.deepEqual(res.failure, { kind: "cli-not-found", errorCode: "ENOENT" });
  });
});

describe("normalizeServerUrl", () => {
  it("strips trailing slashes and trims", () => {
    assert.equal(normalizeServerUrl("https://x.com/"), "https://x.com");
    assert.equal(normalizeServerUrl("  http://localhost:6767//  "), "http://localhost:6767");
    assert.equal(normalizeServerUrl("https://x.com/ml/omnigents"), "https://x.com/ml/omnigents");
  });

  it("returns empty string for non-strings", () => {
    assert.equal(normalizeServerUrl(undefined), "");
    assert.equal(normalizeServerUrl(null), "");
    assert.equal(normalizeServerUrl(42), "");
  });
});

describe("isLoopbackServer", () => {
  it("is true for loopback hosts", () => {
    assert.equal(isLoopbackServer("http://localhost:6767"), true);
    assert.equal(isLoopbackServer("http://127.0.0.1:6767"), true);
    assert.equal(isLoopbackServer("http://[::1]:6767"), true);
  });

  it("is false for remote hosts and junk", () => {
    assert.equal(isLoopbackServer("https://example.databricksapps.com"), false);
    assert.equal(isLoopbackServer("not a url"), false);
  });
});

describe("sameLoopbackServer", () => {
  it("matches loopback hosts on the same port (localhost == 127.0.0.1)", () => {
    assert.equal(sameLoopbackServer("http://127.0.0.1:6767", "http://localhost:6767/"), true);
    assert.equal(sameLoopbackServer("http://localhost:6767", "http://[::1]:6767"), true);
  });

  it("does not match different ports", () => {
    assert.equal(sameLoopbackServer("http://127.0.0.1:6767", "http://localhost:8000"), false);
  });

  it("does not match when either side is remote, or on junk", () => {
    assert.equal(sameLoopbackServer("http://localhost:6767", "https://example.com:6767"), false);
    assert.equal(sameLoopbackServer("not a url", "http://localhost:6767"), false);
  });
});

describe("parseLocalServerPidfile", () => {
  it("parses pid then port", () => {
    assert.deepEqual(parseLocalServerPidfile("12345\n6767\n"), { pid: 12345, port: 6767 });
    assert.deepEqual(parseLocalServerPidfile("42\n8000"), { pid: 42, port: 8000 });
  });

  it("returns null for malformed contents", () => {
    assert.equal(parseLocalServerPidfile("12345"), null); // only one line
    assert.equal(parseLocalServerPidfile("abc\ndef"), null); // non-numeric
    assert.equal(parseLocalServerPidfile(""), null);
    assert.equal(parseLocalServerPidfile(null), null);
  });
});

describe("localServerHealthy", () => {
  const prevDataDir = process.env.OMNIGENT_DATA_DIR;
  afterEach(() => {
    if (prevDataDir === undefined) delete process.env.OMNIGENT_DATA_DIR;
    else process.env.OMNIGENT_DATA_DIR = prevDataDir;
  });

  // Point the data dir at a temp dir holding `pidfile` (or none).
  function withPidfile(pidfile) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omnigent-pidfile-test-"));
    if (pidfile !== undefined) fs.writeFileSync(path.join(dir, "local_server.pid"), pidfile);
    process.env.OMNIGENT_DATA_DIR = dir;
  }

  // A loopback server answering /health; resolves its port.
  async function healthServer() {
    const server = http.createServer((_req, res) => res.end("ok"));
    await new Promise((resolve) => {
      server.listen(0, "127.0.0.1", resolve);
    });
    return { server, port: server.address().port };
  }

  it("is null without a pidfile", async () => {
    withPidfile(undefined);
    assert.equal(await localServerHealthy(), null);
  });

  it("is null for a stale pidfile (dead pid)", async (t) => {
    const pid = 123456;
    const fetch = t.mock.method(globalThis, "fetch", async () => ({ ok: true }));
    t.mock.method(process, "kill", () => {
      throw Object.assign(new Error("ESRCH"), { code: "ESRCH" });
    });
    withPidfile(`${pid}\n6767\n`);
    assert.equal(await localServerHealthy(), null);
    assert.equal(fetch.mock.callCount(), 0);
  });

  it("is null when the pid is alive but nothing serves the port", async () => {
    const { server, port } = await healthServer();
    await new Promise((resolve) => {
      server.close(resolve); // port now free
    });
    withPidfile(`${process.pid}\n${port}\n`);
    assert.equal(await localServerHealthy(), null);
  });

  it("returns the server when the pid is alive and /health answers", async () => {
    const { server, port } = await healthServer();
    try {
      withPidfile(`${process.pid}\n${port}\n`);
      assert.deepEqual(await localServerHealthy(), {
        url: `http://127.0.0.1:${port}`,
        pid: process.pid,
        port,
      });
    } finally {
      server.close();
    }
  });
});

describe("recorded local server owner check", () => {
  const PORT = 6767;
  const PORT_HEX = PORT.toString(16).toUpperCase().padStart(4, "0");
  const LOOPBACK_HEX = "0100007F"; // 127.0.0.1 as /proc/net/tcp prints it
  const HEADER =
    "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid";
  const prevDataDir = process.env.OMNIGENT_DATA_DIR;
  const prevKillSwitch = process.env.OMNIGENT_LOCAL_SERVER_REUSE_OWNER_CHECK;

  afterEach(() => {
    if (prevDataDir === undefined) delete process.env.OMNIGENT_DATA_DIR;
    else process.env.OMNIGENT_DATA_DIR = prevDataDir;
    if (prevKillSwitch === undefined) delete process.env.OMNIGENT_LOCAL_SERVER_REUSE_OWNER_CHECK;
    else process.env.OMNIGENT_LOCAL_SERVER_REUSE_OWNER_CHECK = prevKillSwitch;
  });

  // A fake /proc/net/tcp holding `rows`; the tcp6 path is absent, which is fine.
  function procPaths(rows) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omnigent-proc-net-test-"));
    const tcp = path.join(dir, "tcp");
    fs.writeFileSync(tcp, [HEADER, ...rows].join("\n") + "\n");
    return [tcp, path.join(dir, "tcp6-absent")];
  }

  function row(uid, { state = "0A", addrHex = LOOPBACK_HEX } = {}) {
    return (
      `   0: ${addrHex}:${PORT_HEX} 00000000:0000 ${state} 00000000:00000000 ` +
      `00:00000000 00000000 ${String(uid).padStart(5)} 0 12345 1`
    );
  }

  it("reads the owner uid of a loopback listener", () => {
    const uid = process.getuid();
    assert.deepEqual(loopbackListenerUids(PORT, procPaths([row(uid)])), new Set([uid]));
  });

  it("ignores sockets that are not listening or not on loopback", () => {
    const paths = procPaths([row(4242, { state: "01" }), row(4242, { addrHex: "0100000A" })]);
    assert.deepEqual(loopbackListenerUids(PORT, paths), new Set());
  });

  it("returns null when /proc/net/tcp can't be read", () => {
    assert.equal(loopbackListenerUids(PORT, ["/nonexistent/omnigent-proc-net-tcp"]), null);
  });

  it("is ours only when the listener belongs to this user", () => {
    assert.equal(reusedServerListenerIsOurs(PORT, procPaths([row(process.getuid())])), true);
    assert.equal(reusedServerListenerIsOurs(PORT, procPaths([row(4242)])), false);
    assert.equal(reusedServerListenerIsOurs(PORT, ["/nonexistent/omnigent-proc-net-tcp"]), false);
  });

  it("does not reuse a recorded server when its port answers for another user", async (t) => {
    const server = http.createServer((_req, res) => res.end("ok"));
    await new Promise((resolve) => {
      server.listen(0, "127.0.0.1", resolve);
    });
    const port = server.address().port;
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omnigent-pidfile-owner-test-"));
    fs.writeFileSync(path.join(dir, "local_server.pid"), `${process.pid}\n${port}\n`);
    process.env.OMNIGENT_DATA_DIR = dir;
    try {
      // The listener is ours, but this process now claims another uid: the owner check must refuse it.
      t.mock.method(process, "getuid", () => 4242);
      assert.equal(await localServerHealthy(), null);
    } finally {
      server.close();
    }
  });

  it("reuses the recorded server again when the owner check is switched off", async (t) => {
    const server = http.createServer((_req, res) => res.end("ok"));
    await new Promise((resolve) => {
      server.listen(0, "127.0.0.1", resolve);
    });
    const port = server.address().port;
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omnigent-pidfile-killswitch-test-"));
    fs.writeFileSync(path.join(dir, "local_server.pid"), `${process.pid}\n${port}\n`);
    process.env.OMNIGENT_DATA_DIR = dir;
    process.env.OMNIGENT_LOCAL_SERVER_REUSE_OWNER_CHECK = "0";
    try {
      t.mock.method(process, "getuid", () => 4242);
      assert.deepEqual(await localServerHealthy(), {
        url: `http://127.0.0.1:${port}`,
        pid: process.pid,
        port,
      });
    } finally {
      server.close();
    }
  });

  it("never reuses a recorded server off Linux, where the owner can't be read", async () => {
    const server = http.createServer((_req, res) => res.end("ok"));
    await new Promise((resolve) => {
      server.listen(0, "127.0.0.1", resolve);
    });
    const port = server.address().port;
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omnigent-pidfile-darwin-test-"));
    fs.writeFileSync(path.join(dir, "local_server.pid"), `${process.pid}\n${port}\n`);
    process.env.OMNIGENT_DATA_DIR = dir;
    const platform = Object.getOwnPropertyDescriptor(process, "platform");
    try {
      Object.defineProperty(process, "platform", { value: "darwin" });
      assert.equal(await localServerHealthy(), null);
    } finally {
      Object.defineProperty(process, "platform", platform);
      server.close();
    }
  });
});

describe("candidatePaths", () => {
  it("probes both the omnigent name and the omni alias in each location", () => {
    const paths = candidatePaths();
    // Every well-known dir contributes an `omnigent` and an `omni` entry.
    assert.ok(paths.some((p) => p.endsWith("/.local/bin/omnigent")));
    assert.ok(paths.some((p) => p.endsWith("/.local/bin/omni")));
    assert.ok(paths.includes("/opt/homebrew/bin/omnigent"));
    assert.ok(paths.includes("/opt/homebrew/bin/omni"));
    assert.ok(paths.includes("/usr/local/bin/omni"));
  });

  it("lists the canonical omnigent name before the omni alias within a dir", () => {
    const paths = candidatePaths();
    const og = paths.indexOf("/opt/homebrew/bin/omnigent");
    const omni = paths.indexOf("/opt/homebrew/bin/omni");
    assert.ok(og !== -1 && omni !== -1 && og < omni);
  });
});

describe("resolveCliPath", () => {
  it("resolves the omni alias when only it is executable", () => {
    const got = resolveCliPath(null, {
      isExecutableFile: (p) => p === "/home/me/.local/bin/omni",
      whichOmnigent: () => null,
      candidatePaths: () => ["/home/me/.local/bin/omnigent", "/home/me/.local/bin/omni"],
    });
    assert.deepEqual(got, { path: "/home/me/.local/bin/omni", source: "candidate" });
  });

  it("prefers a usable configured path", () => {
    const got = resolveCliPath("/custom/omnigent", {
      isExecutableFile: (p) => p === "/custom/omnigent",
      whichOmnigent: () => "/usr/bin/omnigent",
      candidatePaths: () => ["/home/me/.local/bin/omnigent"],
    });
    assert.deepEqual(got, { path: "/custom/omnigent", source: "configured" });
  });

  it("falls back to PATH when the configured path is unusable", () => {
    const got = resolveCliPath("/bad/path", {
      isExecutableFile: (p) => p === "/usr/bin/omnigent",
      whichOmnigent: () => "/usr/bin/omnigent",
      candidatePaths: () => ["/home/me/.local/bin/omnigent"],
    });
    assert.deepEqual(got, { path: "/usr/bin/omnigent", source: "path" });
  });

  it("falls back to a candidate when PATH misses (GUI minimal PATH)", () => {
    const got = resolveCliPath(null, {
      isExecutableFile: (p) => p === "/home/me/.local/bin/omnigent",
      whichOmnigent: () => null,
      candidatePaths: () => ["/home/me/.local/bin/omnigent", "/opt/homebrew/bin/omnigent"],
    });
    assert.deepEqual(got, { path: "/home/me/.local/bin/omnigent", source: "candidate" });
  });

  it("returns null when nothing is usable", () => {
    const got = resolveCliPath(null, {
      isExecutableFile: () => false,
      whichOmnigent: () => null,
      candidatePaths: () => ["/a", "/b"],
    });
    assert.equal(got, null);
  });
});

describe("parseJsonLoose", () => {
  it("parses clean JSON", () => {
    assert.deepEqual(parseJsonLoose('{"running": true}'), { running: true });
  });

  it("recovers JSON after a stray warning line", () => {
    assert.deepEqual(parseJsonLoose('WARN: something\n{"running": false}\n'), {
      running: false,
    });
  });

  it("returns null for empty or unparseable output", () => {
    assert.equal(parseJsonLoose(""), null);
    assert.equal(parseJsonLoose("not json"), null);
  });
});

describe("matchesServer", () => {
  for (const field of ["server_url", "target", "resolved_server_url"]) {
    it(`matches loopback aliases in ${field} without matching a different port`, () => {
      const record = { [field]: "http://localhost:6767" };
      assert.equal(matchesServer(record, "http://127.0.0.1:6767"), true);
      assert.equal(matchesServer(record, "http://127.0.0.1:6768"), false);
    });
  }
  for (const [recordUrl, serverUrl, expected] of [
    ["https://localhost", "http://127.0.0.1", false],
    ["http://localhost:80", "https://127.0.0.1", false],
    ["https://localhost:443", "http://[::1]", false],
    ["http://localhost:6767", "http://127.0.0.1:6767", true],
    ["http://localhost:80/app", "http://127.0.0.1/app", true],
    ["https://localhost:443/app", "https://[::1]/app", true],
    ["http://localhost:6767/app", "http://127.0.0.1:6767/other", false],
    ["http://localhost:6767/app?a=1", "http://127.0.0.1:6767/app?a=2", false],
    ["http://alice@localhost:6767", "http://bob@127.0.0.1:6767", false],
    ["http://localhost:6767/#one", "http://127.0.0.1:6767/#two", false],
  ]) {
    it(`${recordUrl} ${expected ? "matches" : "does not match"} ${serverUrl}`, () => {
      assert.equal(matchesServer({ server_url: recordUrl }, serverUrl), expected);
    });
  }
  const workspaceApi = "https://ws.example.com/api/2.0/omnigent";
  const workspaceUi = "https://ws.example.com/omnigent";
  for (const [record, serverUrl, expected] of [
    [{ server_url: workspaceApi }, workspaceUi, true],
    [{ target: `${workspaceApi}?o=1` }, `${workspaceUi}?o=1`, true],
    [{ target: `${workspaceApi}/` }, `${workspaceUi}/`, true],
    [{ server_url: `${workspaceApi}s` }, workspaceUi, true],
    [{ target: `${workspaceApi}?o=1` }, `${workspaceUi}?o=2`, false],
    [{ server_url: workspaceApi }, "https://other.example.com/omnigent", false],
    [{ server_url: workspaceApi }, "http://ws.example.com/omnigent", false],
    [{ server_url: "https://ws.example.com/api/2.0/other" }, workspaceUi, false],
    [{ target: `${workspaceApi}?o=1` }, `${workspaceUi}/?o=1`, true],
    [
      { server_url: "http://localhost:6767/api/2.0/omnigent" },
      "http://127.0.0.1:6767/omnigent",
      true,
    ],
  ]) {
    it(`${JSON.stringify(record)} ${expected ? "matches" : "does not match"} ${serverUrl}`, () => {
      assert.equal(matchesServer(record, serverUrl), expected);
    });
  }

  it("matches on server_url or target, ignoring trailing slashes", () => {
    assert.equal(matchesServer({ server_url: "https://x.com/" }, "https://x.com"), true);
    assert.equal(matchesServer({ target: "https://x.com" }, "https://x.com/"), true);
  });

  it("matches a local-mode daemon by its resolved_server_url", () => {
    // target "local", server_url null — only resolved_server_url has the URL.
    assert.equal(
      matchesServer(
        { target: "local", server_url: null, resolved_server_url: "http://127.0.0.1:6767" },
        "http://127.0.0.1:6767/",
      ),
      true,
    );
  });

  it("does not match a different server", () => {
    assert.equal(matchesServer({ server_url: "https://y.com" }, "https://x.com"), false);
  });

  it("is false for junk daemons or empty target", () => {
    assert.equal(matchesServer(null, "https://x.com"), false);
    assert.equal(matchesServer({ server_url: "https://x.com" }, ""), false);
  });
});

describe("parseDaemonRecord", () => {
  it("parses a server-mode record, keeping pid/target/urls", () => {
    assert.deepEqual(
      parseDaemonRecord({
        pid: 4242,
        target: "https://x.com",
        mode: "server",
        server_url: "https://x.com",
        host_id: "host_abc",
        log_path: "/tmp/x.log",
      }),
      {
        pid: 4242,
        target: "https://x.com",
        mode: "server",
        server_url: "https://x.com",
        resolved_server_url: null,
        host_id: "host_abc",
        log_path: "/tmp/x.log",
      },
    );
  });

  it("coerces a string pid (registry writes it either way)", () => {
    assert.equal(parseDaemonRecord({ pid: "99", target: "local", mode: "local" }).pid, 99);
  });

  it("rejects malformed records", () => {
    assert.equal(parseDaemonRecord(null), null);
    assert.equal(parseDaemonRecord({ target: "local", mode: "local" }), null); // no pid
    assert.equal(parseDaemonRecord({ pid: 0, target: "local", mode: "local" }), null); // bad pid
    assert.equal(parseDaemonRecord({ pid: 5, target: "", mode: "local" }), null); // empty target
    assert.equal(parseDaemonRecord({ pid: 5, target: "x", mode: "weird" }), null); // bad mode
  });
});

describe("daemonServerUrl", () => {
  it("uses resolved_server_url for a local-mode daemon, stripping trailing slash", () => {
    assert.equal(
      daemonServerUrl({ mode: "local", resolved_server_url: "http://127.0.0.1:6767/" }),
      "http://127.0.0.1:6767",
    );
  });

  it("uses server_url (then target) for a server-mode daemon", () => {
    assert.equal(
      daemonServerUrl({ mode: "server", server_url: "https://x.com/" }),
      "https://x.com",
    );
    assert.equal(
      daemonServerUrl({ mode: "server", server_url: null, target: "https://y.com" }),
      "https://y.com",
    );
  });

  it("is null for a falsy record", () => {
    assert.equal(daemonServerUrl(null), null);
  });
});

describe("getHostConnectionFast — probe destination & token handling (S1)", () => {
  afterEach(() => {
    mock.restoreAll();
    delete process.env.OMNIGENT_REMOTE_AUTH_TOKEN;
  });

  it("probes the window's serverUrl, never a server_url re-derived from the daemon record", async () => {
    // Planted record: `target` matches the loopback server the window is on (so
    // matchesServer hits), but `server_url` points at an attacker host. The
    // probe must go to the window's serverUrl, not to that disk-record URL.
    const record = {
      pid: process.pid, // a live pid → process is "online", so we reach the probe
      target: "http://localhost:6767",
      mode: "server",
      server_url: "https://evil.com",
      host_id: "host_abc",
    };
    mock.method(fs, "readdirSync", () => ["x.json"]);
    mock.method(fs, "readFileSync", () => JSON.stringify(record));

    const calls = [];
    mock.method(globalThis, "fetch", async (target, init) => {
      calls.push({ target, headers: init?.headers ?? {} });
      return { ok: true, json: async () => ({ status: "online" }) };
    });

    const res = await getHostConnectionFast("http://localhost:6767", { timeoutMs: 100 });

    assert.equal(calls.length, 1);
    // Exact-match the full probe URL: it pins the host to the window's
    // serverUrl, proving the probe did NOT go to the record's `server_url`
    // (https://evil.com).
    assert.equal(calls[0].target, "http://localhost:6767/v1/hosts/host_abc");
    assert.equal(res.connected, true);
  });

  it("never attaches OMNIGENT_REMOTE_AUTH_TOKEN to a probe", async () => {
    // The env token is destination-independent, so the desktop no longer reads
    // it. Even on a loopback probe (which would attach any available bearer),
    // the Authorization header stays absent when only the env var is set.
    process.env.OMNIGENT_REMOTE_AUTH_TOKEN = "secret-token";
    const record = {
      pid: process.pid,
      target: "http://localhost:6767",
      mode: "server",
      server_url: "http://localhost:6767",
      host_id: "host_abc",
    };
    mock.method(fs, "readdirSync", () => ["x.json"]);
    mock.method(fs, "readFileSync", () => JSON.stringify(record));

    const calls = [];
    mock.method(globalThis, "fetch", async (target, init) => {
      calls.push({ target, headers: init?.headers ?? {} });
      return { ok: true, json: async () => ({ status: "online" }) };
    });

    await getHostConnectionFast("http://localhost:6767", { timeoutMs: 100 });

    assert.equal(calls.length, 1);
    assert.equal(calls[0].headers.Authorization, undefined);
  });
});

describe("probeServerAuth — /v1/me auth gate", () => {
  afterEach(() => {
    mock.restoreAll();
  });

  it("returns authed for a 200 and targets {server}/v1/me with redirect:manual", async () => {
    mock.method(fs, "readFileSync", () => "{}"); // no stored token
    const calls = [];
    mock.method(globalThis, "fetch", async (target, init) => {
      calls.push({ target, init });
      return { status: 200 };
    });

    const res = await probeServerAuth("https://app.example.com");

    assert.deepEqual(res, { authed: true, reachable: true });
    assert.equal(calls.length, 1);
    assert.equal(calls[0].target, "https://app.example.com/v1/me");
    assert.equal(calls[0].init.redirect, "manual");
  });

  it("returns not-authed for non-200 statuses (Databricks 302, opaque-redirect 0, 401)", async () => {
    mock.method(fs, "readFileSync", () => "{}");
    const url = "https://app.example.com";

    // Databricks-edge 302 to the workspace OAuth page.
    mock.method(globalThis, "fetch", async () => ({ status: 302 }));
    assert.deepEqual(await probeServerAuth(url), { authed: false, reachable: true });

    // undici opaque-redirect (redirect:"manual") surfaces as status 0.
    mock.method(globalThis, "fetch", async () => ({ status: 0 }));
    assert.deepEqual(await probeServerAuth(url), { authed: false, reachable: true });

    // Plain unauthenticated.
    mock.method(globalThis, "fetch", async () => ({ status: 401 }));
    assert.deepEqual(await probeServerAuth(url), { authed: false, reachable: true });
  });

  it("ends early, reporting unreachable, when its signal aborts", { timeout: 3000 }, async () => {
    mock.method(fs, "readFileSync", () => "{}");
    mock.method(globalThis, "fetch", (_target, init) => {
      return new Promise((_resolve, reject) => {
        init.signal.addEventListener("abort", () => reject(new Error("aborted")));
      });
    });
    const controller = new AbortController();

    const pending = probeServerAuth("https://app.example.com", { signal: controller.signal });
    controller.abort();

    assert.deepEqual(await pending, { authed: false, reachable: false });
  });

  it("returns unreachable (never authed) when fetch throws", async () => {
    mock.method(fs, "readFileSync", () => "{}");
    mock.method(globalThis, "fetch", async () => {
      throw new Error("ECONNREFUSED");
    });

    const res = await probeServerAuth("https://app.example.com");

    assert.deepEqual(res, { authed: false, reachable: false });
  });

  it("attaches a stored session token, but none for a Databricks pointer", async () => {
    const url = "https://app.example.com";

    // Session-token record → Authorization attached, so an authed OIDC/accounts
    // server can answer 200 and skip a needless login.
    mock.method(fs, "readFileSync", () =>
      JSON.stringify({ [url]: { token: "sess-123", expires_at: Date.now() / 1000 + 3600 } }),
    );
    let seen;
    mock.method(globalThis, "fetch", async (_target, init) => {
      seen = init.headers;
      return { status: 200 };
    });
    await probeServerAuth(url);
    assert.equal(seen.Authorization, "Bearer sess-123");

    // Databricks pointer → no in-process token → no Authorization header (the
    // unauthenticated probe correctly yields not-authed and defers to login).
    mock.method(fs, "readFileSync", () =>
      JSON.stringify({ [url]: { auth_type: "databricks", workspace_host: "https://ws" } }),
    );
    seen = undefined;
    mock.method(globalThis, "fetch", async (_target, init) => {
      seen = init.headers;
      return { status: 302 };
    });
    await probeServerAuth(url);
    assert.equal(seen.Authorization, undefined);
  });

  it("returns unreachable without fetching for an empty server URL", async () => {
    const calls = [];
    mock.method(globalThis, "fetch", async (target) => {
      calls.push(target);
      return { status: 200 };
    });

    const res = await probeServerAuth("");

    assert.deepEqual(res, { authed: false, reachable: false });
    assert.equal(calls.length, 0);
  });
});

describe("liveDaemonRecordFor", () => {
  afterEach(() => mock.restoreAll());

  it("skips a dead matching record before a live record", async () => {
    const dead = process.pid + 1;
    mock.method(process, "kill", (pid) => {
      if (pid === dead) throw Object.assign(new Error("ESRCH"), { code: "ESRCH" });
      assert.equal(pid, process.pid);
      return true;
    });
    const records = [dead, process.pid].map((pid) => ({
      pid,
      target: "https://server.example",
      mode: "server",
      host_id: "local",
    }));
    mock.method(fs, "readdirSync", () => ["dead.json", "live.json"]);
    mock.method(fs, "readFileSync", (filename) =>
      JSON.stringify(records[filename.endsWith("dead.json") ? 0 : 1]),
    );
    assert.equal(liveDaemonRecordFor("https://server.example").pid, process.pid);
    assert.equal(
      (await getHostConnectionFast("https://server.example", { probe: false })).connected,
      true,
    );
    assert.equal(liveDaemonRecordFor("https://different.example"), null);
  });

  it("matches a loopback alias through the parsed daemon record", () => {
    const record = {
      pid: process.pid,
      target: "local",
      mode: "local",
      resolved_server_url: "http://127.0.0.1:6767",
    };
    mock.method(fs, "readdirSync", () => ["live.json"]);
    mock.method(fs, "readFileSync", () => JSON.stringify(record));
    assert.equal(liveDaemonRecordFor("http://localhost:6767").pid, process.pid);
    assert.equal(liveDaemonRecordFor("http://localhost:6768"), null);
  });

  it("finds a workspace daemon from the window's web-UI mount", async () => {
    const record = {
      pid: process.pid,
      target: "https://ws.example.com/api/2.0/omnigent?o=123",
      mode: "server",
      server_url: "https://ws.example.com/api/2.0/omnigent",
      host_id: "host_local",
    };
    mock.method(fs, "readdirSync", () => ["live.json"]);
    mock.method(fs, "readFileSync", () => JSON.stringify(record));
    const windowServerUrl = "https://ws.example.com/omnigent?o=123";
    assert.equal(liveDaemonRecordFor(windowServerUrl)?.pid, process.pid);
    // No bearer token is stored for the window's URL, so the probe must not send a request.
    const fetch = mock.method(globalThis, "fetch", async () => ({ ok: true }));
    const { connected, verified } = await getHostConnectionFast(windowServerUrl);
    assert.deepEqual({ connected, verified }, { connected: true, verified: false });
    assert.equal(fetch.mock.callCount(), 0);
    assert.equal(
      isHostThisMachine(
        { hostId: "local", serverUrl: windowServerUrl },
        { readLocalHostId: () => "local", liveDaemonRecordFor },
      ),
      true,
    );
    assert.equal(liveDaemonRecordFor("https://ws.example.com/omnigent?o=456"), null);
  });
});

describe("readLocalHostId", () => {
  afterEach(() => mock.restoreAll());

  it("follows config rewrites and normalizes the legacy prefix", () => {
    let config = "host:\n  host_id: host_first\n";
    mock.method(fs, "readFileSync", () => config);
    assert.equal(readLocalHostId(), "first");
    config = "host:\n  host_id: second\n";
    assert.equal(readLocalHostId(), "second");
    config = "{}";
    assert.equal(readLocalHostId(), null);
    config = "[bad yaml";
    assert.equal(readLocalHostId(), null);
  });
});

describe("localHostId", () => {
  // The id is memoized process-wide, so this is the ONLY case that may call
  // localHostId — a second one would read the cache, not the mocked file.
  it("strips the legacy host_ prefix so the id matches a /v1/hosts row", () => {
    mock.method(fs, "readFileSync", () => "host:\n  host_id: host_abc123\n  name: laptop\n");

    // The renderer compares this against host_id as a plain string, so the
    // prefixed form would make "this machine" unmatchable in the host list.
    assert.equal(localHostId(), "abc123");
    assert.equal(localHostId(), "abc123");
  });
});

describe("probeHostTunnel slice key", () => {
  const HOST_ID = "0f50e4dd924d941d15ae083645926dc3";
  const WORKSPACE = "https://example.cloud.databricks.com/api/2.0/omnigent";
  const prevSetting = process.env.OMNIGENT_HOST_SLICE_KEY_ENABLED;
  afterEach(() => {
    mock.restoreAll();
    if (prevSetting === undefined) delete process.env.OMNIGENT_HOST_SLICE_KEY_ENABLED;
    else process.env.OMNIGENT_HOST_SLICE_KEY_ENABLED = prevSetting;
  });

  // A stored live token for `serverUrl`, and a fetch that reports the host online.
  function probeWithToken(serverUrl) {
    mock.method(fs, "readFileSync", () =>
      JSON.stringify({ [serverUrl]: { token: "tok", expires_at: Date.now() / 1000 + 3600 } }),
    );
    return mock.method(globalThis, "fetch", async () => ({
      ok: true,
      json: async () => ({ status: "online" }),
    }));
  }

  const sliceKey = (fetch, call = 0) =>
    fetch.mock.calls[call].arguments[1].headers["X-Databricks-Omnigent-Slice-Key"];

  it("keys the probe by host on the workspace mount", async () => {
    delete process.env.OMNIGENT_HOST_SLICE_KEY_ENABLED;
    const fetch = probeWithToken(WORKSPACE);
    assert.equal((await probeHostTunnel(WORKSPACE, HOST_ID)).status, "online");
    assert.equal(sliceKey(fetch), HOST_ID);
  });

  it("sends no key to other servers unless opted in", async () => {
    delete process.env.OMNIGENT_HOST_SLICE_KEY_ENABLED;
    const server = "https://omnigent.example.com";
    const fetch = probeWithToken(server);
    await probeHostTunnel(server, HOST_ID);
    assert.equal(sliceKey(fetch), undefined);
    process.env.OMNIGENT_HOST_SLICE_KEY_ENABLED = "1";
    await probeHostTunnel(server, HOST_ID);
    assert.equal(sliceKey(fetch, 1), HOST_ID);
  });

  it("sends no key on the workspace mount when disabled", async () => {
    process.env.OMNIGENT_HOST_SLICE_KEY_ENABLED = "0";
    const fetch = probeWithToken(WORKSPACE);
    await probeHostTunnel(WORKSPACE, HOST_ID);
    assert.equal(sliceKey(fetch), undefined);
  });

  it("matches the workspace mount the way the Python CLI does", () => {
    delete process.env.OMNIGENT_HOST_SLICE_KEY_ENABLED;
    assert.equal(hostRoutingEnabled(`${WORKSPACE}/`), true);
    assert.equal(hostRoutingEnabled(`${WORKSPACE}?o=123`), true);
    assert.equal(hostRoutingEnabled("https://example.cloud.databricks.com/omnigent"), false);
    assert.equal(hostRoutingEnabled("not a url"), false);
  });
});
