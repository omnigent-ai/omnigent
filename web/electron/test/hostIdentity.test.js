const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const { createServer } = require("node:http");
const { createServer: createTlsServer } = require("node:https");
const os = require("node:os");
const path = require("node:path");
const { performance } = require("node:perf_hooks");
const {
  createHostThisMachineChecker,
  createOmnigentPortsReader,
  createOwnAddressesReader,
  isHostThisMachine,
  hasHostLocalAccess,
  probeOmnigentServer,
} = require("../src/hostIdentity");

it("requires an explicit local or SSH preview grant for privileged reads", () => {
  for (const context of [null, {}, { hostIsThisMachine: false }, { hostIsSshPreview: "true" }]) {
    assert.equal(hasHostLocalAccess(context), false);
  }
  assert.equal(hasHostLocalAccess({ hostIsThisMachine: true }), true);
  assert.equal(hasHostLocalAccess({ hostIsThisMachine: false, hostIsSshPreview: true }), true);
});

it("imports browser IPC and checks injected identities without desktop js-yaml", () => {
  execFileSync(process.execPath, [
    "-e",
    `const assert = require("node:assert/strict");
     const Module = require("node:module");
     const load = Module._load;
     Module._load = function (name, ...args) {
       assert.notEqual(name, "js-yaml", "Browser IPC must not load desktop js-yaml");
       return load.call(this, name, ...args);
     };
     const { isHostThisMachine, SESSION_HOST_PROTOCOL } = require(process.argv[1]);
     require(process.argv[2]);
     assert.equal(SESSION_HOST_PROTOCOL, 1);
     assert.equal(isHostThisMachine(
       { hostId: "local", serverUrl: "https://server.example" },
       { readLocalHostId: () => "local", liveDaemonRecordFor: () => ({ host_id: "local" }) },
     ), true);`,
    require.resolve("../src/hostIdentity"),
    require.resolve("../src/browserIpc"),
  ]);
});

describe("isHostThisMachine", () => {
  for (const { name, hostId, localId, record, expected } of [
    {
      name: "matching identity and live enrollment",
      hostId: "local",
      localId: "local",
      record: { host_id: "local" },
      expected: true,
    },
    {
      name: "legacy prefixed record identity",
      hostId: "local",
      localId: "local",
      record: { host_id: "host_local" },
      expected: true,
    },
    {
      name: "different session host",
      hostId: "remote",
      localId: "local",
      record: { host_id: "local" },
      expected: false,
    },
    {
      name: "no live enrollment",
      hostId: "local",
      localId: "local",
      record: null,
      expected: false,
    },
    {
      name: "record for another identity",
      hostId: "local",
      localId: "local",
      record: { host_id: "old" },
      expected: false,
    },
    {
      name: "legacy record without identity",
      hostId: "local",
      localId: "local",
      record: {},
      expected: true,
    },
    { name: "null session host", hostId: null, localId: "local", record: {}, expected: false },
    { name: "empty session host", hostId: "", localId: "local", record: {}, expected: false },
    { name: "no local identity", hostId: "local", localId: null, record: {}, expected: false },
  ]) {
    it(name, () => {
      let enrollmentReads = 0;
      const cli = {
        readLocalHostId: () => localId,
        liveDaemonRecordFor: (serverUrl) => {
          enrollmentReads++;
          assert.equal(serverUrl, "https://server.example");
          return record;
        },
      };
      assert.equal(
        isHostThisMachine({ hostId, serverUrl: "https://server.example" }, cli),
        expected,
      );
      assert.equal(enrollmentReads, hostId && hostId === localId ? 1 : 0);
    });
  }
});

describe("cached host eligibility", () => {
  it("expires grants with the production clock despite a backward wall-clock correction", (t) => {
    let elapsed = 0;
    let wallTime = 60_000;
    let live = true;
    let enrollmentReads = 0;
    t.mock.method(performance, "now", () => elapsed);
    t.mock.method(Date, "now", () => wallTime);
    const check = createHostThisMachineChecker({
      cli: {
        readLocalHostId: () => "local",
        liveDaemonRecordFor: () => {
          enrollmentReads++;
          return live ? { host_id: "local" } : null;
        },
      },
    });
    const context = { hostId: "local", serverUrl: "https://server.example" };
    assert.equal(check(context), true);
    live = false;
    wallTime -= 60_000;
    elapsed = 999;
    assert.equal(check(context), true);
    assert.equal(enrollmentReads, 1);
    elapsed = 1001;
    assert.equal(check(context), false);
    assert.equal(enrollmentReads, 2);
  });

  it("reuses reads within one second, isolates host/server pairs, and expires grants and denials", () => {
    let now = 0;
    let localId = "local";
    let live = true;
    let identityReads = 0;
    let enrollmentReads = 0;
    const check = createHostThisMachineChecker({
      now: () => now,
      cli: {
        readLocalHostId: () => {
          identityReads++;
          return localId;
        },
        liveDaemonRecordFor: () => {
          enrollmentReads++;
          return live ? { host_id: localId } : null;
        },
      },
    });
    const context = { hostId: "local", serverUrl: "https://server.example" };
    assert.equal(check(context), true);
    assert.equal(check(context), true);
    now = 999;
    live = false;
    assert.equal(check(context), true);
    assert.equal(identityReads, 1);
    assert.equal(enrollmentReads, 1);
    assert.equal(check({ ...context, serverUrl: "https://other.example" }), false);
    assert.equal(check({ ...context, hostId: "remote" }), false);
    assert.equal(identityReads, 3);
    assert.equal(enrollmentReads, 2);
    now = 1000;
    assert.equal(check(context), false);
    assert.equal(identityReads, 4);
    assert.equal(enrollmentReads, 3);
    live = true;
    now = 1999;
    assert.equal(check(context), false);
    now = 2000;
    assert.equal(check(context), true);
    localId = "changed";
    now = 3000;
    assert.equal(check(context), false);
    assert.equal(identityReads, 6);
    assert.equal(enrollmentReads, 4);
    assert.equal(check({ ...context, hostId: null }), false);
    assert.equal(identityReads, 6);
  });
});

/** A `cli` stand-in with no daemon or dedicated records, so tests never read the real state. */
function noLocalState(overrides = {}) {
  return {
    readDaemonRecords: () => [],
    readDedicatedServerRecords: () => [],
    isPidAlive: () => true,
    daemonServerUrl: () => null,
    ...overrides,
  };
}

/** Lets queued probe promises settle. */
const settle = () =>
  new Promise((resolve) => {
    setImmediate(resolve);
  });

describe("omnigent server ports reader", () => {
  it("collects loopback ports of pinned windows and the pidfile, with their source", () => {
    const reader = createOmnigentPortsReader({
      serverUrls: () => [
        "http://127.0.0.1:6767/",
        "https://example.com/",
        "http://localhost/",
        null,
      ],
      readPidfile: () => ({ pid: 1, port: 7000 }),
      cli: noLocalState(),
      probe: async () => null,
    });
    const ports = reader();
    assert.equal(ports.get(6767), "open window");
    assert.equal(ports.get(80), "open window");
    assert.equal(ports.get(7000), "local server pidfile");
    assert.equal(ports.has(443), false);
  });

  it("reads at most once per ttl", () => {
    let clock = 0;
    let reads = 0;
    const reader = createOmnigentPortsReader({
      serverUrls: () => ["http://127.0.0.1:6767/"],
      readPidfile: () => {
        reads += 1;
        return null;
      },
      cli: noLocalState(),
      probe: async () => null,
      now: () => clock,
      ttlMs: 1000,
    });
    reader();
    clock = 999;
    reader();
    assert.equal(reads, 1);
    clock = 1000;
    reader();
    assert.equal(reads, 2);
  });

  it("ignores a pidfile with an invalid port", () => {
    const reader = createOmnigentPortsReader({
      serverUrls: () => [],
      readPidfile: () => ({ pid: 1, port: 0 }),
      cli: noLocalState(),
      probe: async () => null,
    });
    assert.equal(reader().size, 0);
  });

  it("keeps window ports when local state is unreadable", () => {
    const reader = createOmnigentPortsReader({
      serverUrls: () => ["http://[::1]:8123"],
      readPidfile: () => {
        throw new Error("EACCES");
      },
      cli: noLocalState(),
      probe: async () => null,
    });
    assert.deepEqual([...reader().keys()], [8123]);
  });

  it("takes live host daemon and dedicated server ports, skipping dead processes", () => {
    const reader = createOmnigentPortsReader({
      cli: noLocalState({
        readDaemonRecords: () => [{ pid: 5 }, { pid: 6 }],
        daemonServerUrl: () => "http://127.0.0.1:7100",
        readDedicatedServerRecords: () => [
          { pid: 8, port: 8123 },
          { pid: 9, port: 8124 },
        ],
        isPidAlive: (pid) => pid !== 6 && pid !== 9,
      }),
      probe: async () => null,
    });
    const ports = reader();
    assert.equal(ports.get(7100), "host daemon pid 5");
    assert.equal(ports.get(8123), "dedicated server pid 8");
    assert.equal(ports.has(8124), false);
  });

  it("keeps a port refused until its identity probe answers, then drops it once no Omnigent answers", async () => {
    const undetermined = createOmnigentPortsReader({
      serverUrls: () => ["http://127.0.0.1:6767/"],
      cli: noLocalState(),
      probe: async () => null,
    });
    assert.equal(undetermined().has(6767), true, "unprobed ports stay refused");
    await settle();
    assert.equal(undetermined().has(6767), true, "an undetermined probe stays refused");

    const absent = createOmnigentPortsReader({
      serverUrls: () => ["http://127.0.0.1:6767/"],
      cli: noLocalState(),
      probe: async () => false,
    });
    absent();
    await settle();
    assert.equal(absent().has(6767), false, "a port with no Omnigent server is opened");
  });

  it("probes a port again after five seconds and retries an undetermined one sooner", async () => {
    let clock = 0;
    const timeouts = [];
    let answer = null;
    const reader = createOmnigentPortsReader({
      serverUrls: () => ["http://127.0.0.1:6767/"],
      cli: noLocalState(),
      now: () => clock,
      ttlMs: 0,
      probe: async (port, { timeoutMs }) => {
        timeouts.push(timeoutMs);
        return answer;
      },
    });
    reader();
    await settle();
    clock = 500;
    reader();
    await settle();
    assert.deepEqual(timeouts, [1000, 2000], "an undetermined probe retries after 0.5s, doubled");
    answer = false;
    clock = 2600;
    reader();
    await settle();
    clock = 2600 + 4999;
    reader();
    assert.equal(timeouts.length, 3, "no re-probe before five seconds");
  });
});

describe("Omnigent identity probe", () => {
  const omnigentAnswer = {
    ok: true,
    headers: { get: () => "application/json" },
    json: async () => ({ manifest_version: 1 }),
  };
  const refusedFetch = () =>
    Promise.reject(
      Object.assign(new TypeError("fetch failed"), { cause: { code: "ECONNREFUSED" } }),
    );
  const timedOutFetch = () =>
    Promise.reject(Object.assign(new Error("timed out"), { name: "TimeoutError" }));

  it("is true when the IPv4 loopback serves a manifest with a numeric manifest_version", async () => {
    const fetchImpl = (url) =>
      url.startsWith("http://127.0.0.1:") ? Promise.resolve(omnigentAnswer) : refusedFetch();
    assert.equal(await probeOmnigentServer(8000, { fetchImpl, tlsFetchImpl: refusedFetch }), true);
  });

  it("is true for any plain-HTTP answer without a manifest, since an older Omnigent server answers that way", async () => {
    const answers = [
      { ok: true, headers: { get: () => "application/json" }, json: async () => ({ ok: true }) },
      { ok: true, headers: { get: () => "text/html" }, json: async () => ({}) },
      { ok: false, headers: { get: () => "text/plain" }, json: async () => ({}) },
    ];
    const results = await Promise.all(
      answers.map((answer) => {
        const fetchImpl = (url) =>
          url.startsWith("http://127.0.0.1:") ? Promise.resolve(answer) : refusedFetch();
        return probeOmnigentServer(8000, { fetchImpl, tlsFetchImpl: refusedFetch });
      }),
    );
    assert.deepEqual(results, [true, true, true]);
  });

  it("is false when every loopback family refuses the connection", async () => {
    assert.equal(
      await probeOmnigentServer(8000, { fetchImpl: refusedFetch, tlsFetchImpl: refusedFetch }),
      false,
    );
  });

  it("is null when the probe times out", async () => {
    assert.equal(
      await probeOmnigentServer(8000, { fetchImpl: timedOutFetch, tlsFetchImpl: timedOutFetch }),
      null,
    );
  });

  it("is true for a listener that answers plain HTTP with HTML, and is false for a TLS-only answer", async () => {
    const htmlAnswer = {
      ok: true,
      headers: { get: () => "text/html" },
      json: async () => ({}),
    };
    const tlsCalls = [];
    const fetchImpl = () => Promise.resolve(htmlAnswer);
    const tlsFetchImpl = (url) => {
      tlsCalls.push(url);
      return Promise.resolve(htmlAnswer);
    };
    assert.equal(await probeOmnigentServer(8000, { fetchImpl, tlsFetchImpl }), true);
    assert.deepEqual(tlsCalls, [], "an HTTP answer never falls back to TLS");

    const dropped = () => Promise.reject(new Error("socket hang up"));
    const fallback = await probeOmnigentServer(8000, { fetchImpl: dropped, tlsFetchImpl });
    assert.equal(fallback, false);
    assert.equal(tlsCalls.length, 2, "one TLS probe per loopback family");
  });
});

describe("Omnigent identity probe over TLS and IPv6", () => {
  const refusedFetch = () =>
    Promise.reject(
      Object.assign(new TypeError("fetch failed"), { cause: { code: "ECONNREFUSED" } }),
    );
  const droppedFetch = () => Promise.reject(new Error("socket hang up"));

  it("does not ask over TLS after a timeout or a refusal", async () => {
    let tlsAsked = 0;
    const tlsFetchImpl = async () => {
      tlsAsked += 1;
      return { ok: false, headers: { get: () => null }, json: async () => null };
    };
    const timedOut = () =>
      Promise.reject(Object.assign(new Error("timed out"), { name: "TimeoutError" }));
    assert.equal(await probeOmnigentServer(8000, { fetchImpl: timedOut, tlsFetchImpl }), null);
    assert.equal(await probeOmnigentServer(8000, { fetchImpl: refusedFetch, tlsFetchImpl }), false);
    assert.equal(tlsAsked, 0);
  });

  it("reads a TLS answer from a listener that drops plain HTTP, and a failed TLS attempt as unknown", async () => {
    const tlsAnswer = {
      ok: true,
      headers: { get: () => "application/json" },
      json: async () => ({ manifest_version: 1 }),
    };
    assert.equal(
      await probeOmnigentServer(8000, {
        fetchImpl: droppedFetch,
        tlsFetchImpl: async () => tlsAnswer,
      }),
      true,
    );
    assert.equal(
      await probeOmnigentServer(8000, {
        fetchImpl: droppedFetch,
        tlsFetchImpl: () =>
          Promise.reject(Object.assign(new Error("reset"), { code: "ECONNRESET" })),
      }),
      null,
    );
  });

  it("treats a certificate error from a TLS listener as unknown", async () => {
    const selfSignedTls = () =>
      Promise.reject(
        Object.assign(new TypeError("fetch failed"), {
          cause: { code: "DEPTH_ZERO_SELF_SIGNED_CERT" },
        }),
      );
    assert.equal(
      await probeOmnigentServer(8000, { fetchImpl: droppedFetch, tlsFetchImpl: selfSignedTls }),
      null,
    );
  });

  /** Start a TLS-only listener with a fresh self-signed certificate, or skip without openssl. */
  async function selfSignedTlsServer(t, handler) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omnigent-tls-probe-"));
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
    const key = path.join(dir, "key.pem");
    const cert = path.join(dir, "cert.pem");
    try {
      execFileSync(
        "openssl",
        [
          "req",
          "-x509",
          "-newkey",
          "rsa:2048",
          "-nodes",
          "-keyout",
          key,
          "-out",
          cert,
          "-days",
          "1",
          "-subj",
          "/CN=localhost",
        ],
        { stdio: "ignore" },
      );
    } catch {
      t.skip("openssl is not available");
      return null;
    }
    const server = createTlsServer(
      { key: fs.readFileSync(key), cert: fs.readFileSync(cert) },
      handler,
    );
    await new Promise((resolve) => {
      server.listen(0, "127.0.0.1", resolve);
    });
    t.after(() => server.close());
    return server;
  }

  it("keeps refusing a port whose self-signed TLS listener serves an Omnigent manifest", async (t) => {
    const server = await selfSignedTlsServer(t, (req, res) => {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ manifest_version: 1 }));
    });
    if (!server) return;
    const port = server.address().port;
    assert.equal(await probeOmnigentServer(port), null);
    let clock = 0;
    const read = createOmnigentPortsReader({
      serverUrls: () => [`http://127.0.0.1:${port}/`],
      cli: noLocalState(),
      now: () => clock,
    });
    assert.ok(read().has(port));
    await new Promise((resolve) => {
      setTimeout(resolve, 1500);
    });
    clock += 10_000;
    assert.ok(read().has(port), "an unreadable TLS manifest never clears the port");
  });

  it("treats a self-signed TLS dev server's port as unknown", async (t) => {
    const server = await selfSignedTlsServer(t, (req, res) => {
      res.writeHead(200, { "content-type": "text/html" });
      res.end("<html>dev server</html>");
    });
    if (!server) return;
    assert.equal(await probeOmnigentServer(server.address().port), null);
  });

  it("keeps the port of a plain-HTTP server with no manifest route refused", async (t) => {
    // Answers like an Omnigent server older than the manifest route: no JSON manifest.
    const server = createServer((req, res) => {
      res.writeHead(404, { "content-type": "text/plain" });
      res.end("not found");
    });
    await new Promise((resolve) => {
      server.listen(0, "127.0.0.1", resolve);
    });
    t.after(() => server.close());
    const { port } = server.address();
    assert.equal(await probeOmnigentServer(port), true);
    const probes = [];
    const read = createOmnigentPortsReader({
      cli: noLocalState({ readDedicatedServerRecords: () => [{ pid: 1, port }] }),
      probe: (candidate) => {
        const result = probeOmnigentServer(candidate);
        probes.push(result);
        return result;
      },
    });
    assert.equal(read().has(port), true);
    await Promise.all(probes);
    await settle();
    assert.equal(read().has(port), true);
  });

  it("finds an Omnigent server bound only to IPv6 loopback", async (t) => {
    const server = createServer((req, res) => {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ manifest_version: 1 }));
    });
    try {
      await new Promise((resolve, reject) => {
        server.once("error", reject);
        server.listen(0, "::1", resolve);
      });
    } catch {
      return t.skip("no IPv6 loopback on this host");
    }
    t.after(() => server.close());
    assert.equal(await probeOmnigentServer(server.address().port), true);
  });

  it("keeps a port that only an IPv6-loopback Omnigent server answers on", async (t) => {
    const server = createServer((req, res) => {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ manifest_version: 1 }));
    });
    try {
      await new Promise((resolve, reject) => {
        server.once("error", reject);
        server.listen(0, "::1", resolve);
      });
    } catch {
      return t.skip("no IPv6 loopback on this host");
    }
    t.after(() => server.close());
    const { port } = server.address();
    const probes = [];
    const read = createOmnigentPortsReader({
      cli: noLocalState({ readDedicatedServerRecords: () => [{ pid: 1, port }] }),
      probe: (candidate) => {
        const result = probeOmnigentServer(candidate);
        probes.push(result);
        return result;
      },
    });
    assert.equal(read().has(port), true);
    await Promise.all(probes);
    await settle();
    assert.equal(read().has(port), true);
  });
});

describe("own interface addresses reader", () => {
  const interfaces = () => ({
    lo: [{ address: "127.0.0.1", internal: true }],
    eth0: [
      { address: "203.0.113.5", internal: false },
      { address: "fe80::1%eth0", internal: false },
    ],
  });

  it("reports non-loopback interface addresses in any written form", () => {
    const addresses = createOwnAddressesReader({ interfaces })();
    assert.equal(addresses.has("203.0.113.5"), true);
    assert.equal(addresses.has("[fe80::1]"), true);
    assert.equal(addresses.has("127.0.0.1"), false, "loopback is handled as localhost");
    assert.equal(addresses.has("198.51.100.9"), false);
  });

  it("matches this machine's own address in IPv4-mapped hex and NAT64 forms", () => {
    const addresses = createOwnAddressesReader({ interfaces })();
    // The URL parser writes an IPv4-mapped literal in hex: 203.0.113.5 is cb00:7105.
    assert.equal(addresses.has("[::ffff:cb00:7105]"), true);
    assert.equal(addresses.has("::FFFF:CB00:7105"), true);
    assert.equal(addresses.has("[0:0:0:0:0:ffff:cb00:7105]"), true);
    assert.equal(addresses.has("[::ffff:cb00:7106]"), false);
    // NAT64 (64:ff9b::/96) carries the same IPv4, in dotted and in hex form.
    assert.equal(addresses.has("[64:ff9b::203.0.113.5]"), true);
    assert.equal(addresses.has("[64:ff9b::cb00:7105]"), true);
    assert.equal(addresses.has("[64:FF9B:0:0:0:0:CB00:7105]"), true);
    assert.equal(addresses.has("[64:ff9b::cb00:7106]"), false);
    assert.equal(addresses.has("[64:ff9b:1::cb00:7105]"), false);
  });

  it("reads the interfaces at most once per five seconds and keeps the last good set on failure", () => {
    let clock = 0;
    let fail = false;
    let reads = 0;
    const readInterfaces = () => {
      reads += 1;
      if (fail) throw new Error("unreadable");
      return interfaces();
    };
    const addresses = createOwnAddressesReader({ interfaces: readInterfaces, now: () => clock })();
    assert.equal(addresses.has("203.0.113.5"), true);
    clock = 4999;
    addresses.has("203.0.113.5");
    assert.equal(reads, 1);
    clock = 5000;
    fail = true;
    assert.equal(addresses.has("203.0.113.5"), true, "a failed read keeps the last good set");
    assert.equal(reads, 2);
  });
});
