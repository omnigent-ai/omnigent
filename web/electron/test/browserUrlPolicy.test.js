// Tests for the agent-navigation URL allowlist (src/browserUrlPolicy.js),
// run with `node --test`. Pure function — no Electron needed.
//
// The security property under test: a model-issued `browser_navigate` must not
// be able to reach file://, cloud-metadata / loopback / private-range hosts,
// or any non-http(s) scheme (else it screenshots the bytes back out = SSRF +
// local-file read + exfil). Normal public https must still be allowed.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const {
  checkAgentNavigation,
  isAgentConnectionAllowed,
  isAgentNavigationAllowed,
  isDirectOnly,
  isLoopbackPreviewUrl,
  isProxyAddress,
  proxyHosts,
} = require("../src/browserUrlPolicy");

describe("browserUrlPolicy — agent navigation allowlist", () => {
  it("allows canonical loopback and *.localhost destinations with loopback eligibility", () => {
    for (const host of [
      "localhost",
      "127.0.0.1",
      "[::1]",
      "app.localhost",
      "spog.dev.localhost",
      "xn--bcher-kva.localhost",
    ]) {
      assert.equal(
        isAgentNavigationAllowed(`http://${host}:5173/`, { allowLocalhost: true }).ok,
        true,
      );
      assert.equal(isAgentNavigationAllowed(`https://${host}/`, { allowLocalhost: true }).ok, true);
      const blocked = isAgentNavigationAllowed(`http://${host}/`);
      assert.equal(blocked.ok, false);
      assert.equal(blocked.localhostBlocked, true);
    }
    assert.equal(
      isAgentNavigationAllowed("https://SPOG.dev.localhost:23090/one?view=1", {
        allowLocalhost: true,
      }).ok,
      true,
    );
    for (const url of [
      "http://.localhost/",
      "http://a..localhost/",
      "http://%2e.localhost/",
      "http://localhost./",
      "http://app.localhost./",
      "http://[::ffff:127.0.0.1]:5173/",
      "http://[::127.0.0.1]/",
      "http://127.2.3.4",
      "http://0.0.0.0",
      "http://[::]",
      "http://169.254.169.254",
      "http://10.0.0.1",
      "http://172.16.0.1",
      "http://192.168.1.1",
      "file:///tmp/a",
      "data:text/html,test",
    ]) {
      assert.equal(isAgentNavigationAllowed(url, { allowLocalhost: true }).ok, false, url);
      assert.equal(isAgentNavigationAllowed(url).localhostBlocked, undefined, url);
    }
  });
  it("allows ordinary public http(s) URLs", () => {
    for (const url of [
      "https://example.com/",
      "http://example.com/path?q=1",
      "https://sub.domain.example.org/a/b",
      "https://example.com:8443/x", // non-loopback host with a port is fine
    ]) {
      assert.equal(isAgentNavigationAllowed(url).ok, true, `expected allow: ${url}`);
    }
  });

  it("rejects non-http(s) schemes (file/chrome/devtools/data/blob/javascript/about)", () => {
    for (const url of [
      "file:///home/user/.ssh/id_rsa",
      "file:///etc/passwd",
      "chrome://settings",
      "devtools://devtools/bundled/inspector.html",
      "data:text/html,<script>alert(1)</script>",
      "blob:https://example.com/uuid",
      "javascript:alert(document.cookie)",
      "about:blank",
    ]) {
      const v = isAgentNavigationAllowed(url);
      assert.equal(v.ok, false, `expected reject: ${url}`);
      assert.match(v.error, /navigation blocked/);
    }
  });

  it("blocks cloud metadata + link-local (169.254.0.0/16)", () => {
    for (const url of [
      "http://169.254.169.254/latest/meta-data/",
      "http://169.254.169.254/",
      "http://169.254.0.1/",
      "https://169.254.169.254/latest/meta-data/iam/security-credentials/",
    ]) {
      assert.equal(isAgentNavigationAllowed(url).ok, false, `expected reject: ${url}`);
    }
  });

  it("blocks loopback: localhost, *.localhost, 127.0.0.0/8, ::1", () => {
    for (const url of [
      "http://localhost/",
      "http://localhost:6767/health",
      "http://app.localhost/",
      "http://localhost./",
      "http://app.localhost./",
      "http://127.0.0.1/",
      "http://127.0.0.1:8080/admin",
      "http://127.5.6.7/",
      "http://[::1]/",
    ]) {
      assert.equal(isAgentNavigationAllowed(url).ok, false, `expected reject: ${url}`);
    }
  });

  it("blocks RFC-1918 private ranges (10/8, 172.16/12, 192.168/16)", () => {
    for (const url of [
      "http://10.0.0.1/",
      "http://10.255.255.255/",
      "http://172.16.0.1/",
      "http://172.20.10.5/",
      "http://172.31.255.255/",
      "http://192.168.0.1/",
      "http://192.168.1.100/internal",
    ]) {
      assert.equal(isAgentNavigationAllowed(url).ok, false, `expected reject: ${url}`);
    }
  });

  it("allows the 172.x hosts that are NOT in the private /12 (172.15, 172.32)", () => {
    assert.equal(isAgentNavigationAllowed("http://172.15.0.1/").ok, true);
    assert.equal(isAgentNavigationAllowed("http://172.32.0.1/").ok, true);
  });

  it("canonicalizes obfuscated IPv4 forms before checking (integer/hex/octal)", () => {
    // WHATWG URL normalizes these to 127.0.0.1 — the allowlist must still block.
    for (const url of [
      "http://2130706433/", // 127.0.0.1 as a 32-bit int
      "http://0x7f000001/", // 127.0.0.1 as hex
      "http://0177.0.0.1/", // 127.0.0.1 with an octal first octet
    ]) {
      assert.equal(isAgentNavigationAllowed(url).ok, false, `expected reject: ${url}`);
    }
  });

  it("rejects empty / malformed / non-string input without throwing", () => {
    for (const bad of ["", "   ", "not a url", "://missing-scheme", null, undefined, 42]) {
      const v = isAgentNavigationAllowed(bad);
      assert.equal(v.ok, false);
    }
  });

  it("blocks IPv6 spellings of loopback, private, and metadata addresses", () => {
    for (const url of [
      "http://[::ffff:127.0.0.1]:8080/", // serialized as [::ffff:7f00:1]
      "http://[::ffff:7f00:1]/",
      "http://[::ffff:10.0.0.1]/",
      "http://[::ffff:192.168.1.1]/",
      "http://[::ffff:169.254.169.254]/latest/meta-data/",
      "http://[::ffff:100.100.100.200]/", // CGNAT-range metadata
      "http://[::127.0.0.1]/", // IPv4-compatible, serialized as [::7f00:1]
      "http://[::]/",
      "http://[0:0:0:0:0:0:0:1]/",
      "http://[64:ff9b::127.0.0.1]/", // NAT64
      "http://[2002:7f00:1::]/", // 6to4
      "http://[2001::1]/", // Teredo
      "http://[fc00::1]/", // unique-local
      "http://[fd12::1]/",
      "http://[fe80::1]/",
      "http://[febf::1]/", // top of fe80::/10
      "http://[fec0::1]/", // site-local
      "http://[ff02::1]/", // multicast
      "http://[2001:db8::1]/",
      "http://[2001:1ff:ffff::1]/", // top of 2001::/23
      "http://[3fff::1]/", // documentation; global to ssrf.py, blocked here on purpose
      "http://[3fff:fff:ffff::1]/",
    ]) {
      assert.equal(isAgentNavigationAllowed(url).ok, false, `expected reject: ${url}`);
    }
  });

  it("blocks shared, reserved, multicast and documentation IPv4 ranges", () => {
    for (const url of [
      "http://100.64.0.1/",
      "http://100.100.100.200/",
      "http://100.127.255.255/",
      "http://192.0.0.1/",
      "http://192.0.0.9/", // anycast; global to ssrf.py, blocked here on purpose
      "http://192.0.0.255/",
      "http://192.0.2.1/",
      "http://198.18.0.1/",
      "http://198.51.100.1/",
      "http://203.0.113.1/",
      "http://224.0.0.1/",
      "http://240.0.0.1/",
      "http://255.255.255.255/",
    ]) {
      assert.equal(isAgentNavigationAllowed(url).ok, false, `expected reject: ${url}`);
    }
  });

  it("allows public IPv4 and IPv6 literals next to the blocked ranges", () => {
    // Protocol-assignment exceptions remain conservatively excluded.
    for (const host of ["2001:3::1", "2001:4:112::1"]) {
      assert.equal(isAgentNavigationAllowed(`http://[${host}]/`).ok, false, host);
    }
    for (const url of [
      "http://8.8.8.8/",
      "http://100.63.255.255/",
      "http://100.128.0.1/",
      "http://169.253.0.1/",
      "http://192.0.1.1/",
      "http://198.20.0.1/",
      "http://223.255.255.254/",
      "http://[2606:4700:4700::1111]/",
      "https://[2001:4860:4860::8888]/",
      "http://[2001:200::1]/", // first address past 2001::/23
      "http://[3fff:1000::1]/", // first address past 3fff::/20
      "http://[::ffff:8.8.8.8]/",
      "http://[64:ff9b::8.8.8.8]/", // NAT64 to a public IPv4
    ]) {
      assert.equal(isAgentNavigationAllowed(url).ok, true, `expected allow: ${url}`);
    }
  });
});

/** A resolver stub that records lookups and answers from a fixed table. */
function fakeResolver(table) {
  const lookups = [];
  const resolveHost = async (hostname) => {
    lookups.push(hostname);
    const answer = table[hostname];
    if (answer instanceof Error) throw answer;
    return answer ?? [];
  };
  return { resolveHost, lookups };
}

describe("browserUrlPolicy — DNS-aware agent navigation", () => {
  const { resolveHost, lookups } = fakeResolver({
    "lvh.me": ["127.0.0.1"],
    "127.0.0.1.nip.io": ["127.0.0.1"],
    "metadata.example": ["169.254.169.254"],
    "intranet.example": ["10.0.0.5"],
    "mapped.example": ["::ffff:127.0.0.1"],
    "ula.example": ["fd00::5"],
    "split.example": ["93.184.215.14", "192.168.1.10"],
    "example.com": ["93.184.215.14", "2606:2800:21f:cb07:6820:80da:af6b:8b2c"],
    "missing.example": new Error("ENOTFOUND"),
  });

  const verdictsFor = (hosts) =>
    Promise.all(hosts.map((host) => checkAgentNavigation(`http://${host}:8899/`, { resolveHost })));

  it("blocks a hostname if any resolved address is internal", async () => {
    const hosts = [
      "lvh.me",
      "127.0.0.1.nip.io",
      "metadata.example",
      "intranet.example",
      "mapped.example",
      "ula.example",
      "split.example",
    ];
    for (const [i, verdict] of (await verdictsFor(hosts)).entries()) {
      assert.equal(verdict.ok, false, hosts[i]);
      assert.match(verdict.error, /does not resolve to a public address/);
    }
  });

  it("fails closed when a hostname does not resolve or resolves to nothing", async () => {
    const verdicts = await verdictsFor(["missing.example", "empty.example"]);
    assert.deepEqual(
      verdicts.map((verdict) => verdict.ok),
      [false, false],
    );
  });

  it("allows a hostname whose addresses are all public", async () => {
    assert.deepEqual(await checkAgentNavigation("https://example.com/", { resolveHost }), {
      ok: true,
    });
  });

  it("does not resolve literals, rejected URLs, or the exact Arca loopback hosts", async () => {
    lookups.length = 0;
    assert.equal((await checkAgentNavigation("http://8.8.8.8/", { resolveHost })).ok, true);
    assert.equal((await checkAgentNavigation("file:///etc/passwd", { resolveHost })).ok, false);
    assert.equal((await checkAgentNavigation("http://[fd12::1]/", { resolveHost })).ok, false);
    const arca = { resolveHost, allowLocalhost: true };
    assert.equal((await checkAgentNavigation("http://localhost:5173/", arca)).ok, true);
    // Chromium resolves *.localhost to loopback itself; the connected-address
    // check verifies where the request actually went.
    assert.equal((await checkAgentNavigation("http://spog.dev.localhost:5173/", arca)).ok, true);
    assert.deepEqual(lookups, []);
    assert.equal(
      (await checkAgentNavigation("http://spog.dev.localhost:5173/", { resolveHost })).ok,
      false,
    );
    // Only the final label decides; a public domain containing "localhost" still resolves.
    assert.equal((await checkAgentNavigation("http://localhost.lvh.me/", arca)).ok, false);
    assert.deepEqual(lookups, ["localhost.lvh.me"]);
    // A DNS alias for loopback is not part of the Arca exception.
    assert.equal((await checkAgentNavigation("http://lvh.me:5173/", arca)).ok, false);
  });
});

describe("browserUrlPolicy — connected address check", () => {
  it("blocks a response served from an internal address", () => {
    for (const ip of [
      "127.0.0.1",
      "10.0.0.5",
      "169.254.169.254",
      "::1",
      "::ffff:7f00:1",
      "fd00::1",
    ]) {
      const verdict = isAgentConnectionAllowed("https://rebind.example/", ip);
      assert.equal(verdict.ok, false, ip);
      assert.match(verdict.error, /navigation blocked/);
    }
  });

  it("allows public addresses", () => {
    for (const ip of ["93.184.215.14", "2606:4700:4700::1111"]) {
      assert.equal(isAgentConnectionAllowed("https://example.com/", ip).ok, true, ip);
    }
  });

  it("blocks a response that reports no connected address", () => {
    for (const ip of [undefined, ""]) {
      const verdict = isAgentConnectionAllowed("https://example.com/", ip);
      assert.equal(verdict.ok, false, String(ip));
      assert.match(verdict.error, /no connected address/);
    }
  });

  it("allows loopback only for the exact Arca hosts when eligible", () => {
    const eligible = { allowLocalhost: true };
    assert.equal(
      isAgentConnectionAllowed("http://localhost:5173/", "127.0.0.1", eligible).ok,
      true,
    );
    assert.equal(isAgentConnectionAllowed("http://[::1]:5173/", "::1", eligible).ok, true);
    assert.equal(isAgentConnectionAllowed("http://localhost:5173/", "127.0.0.1").ok, false);
    assert.equal(isAgentConnectionAllowed("http://lvh.me:5173/", "127.0.0.1", eligible).ok, false);
  });

  it("allows *.localhost only when an eligible view connected to loopback", () => {
    const eligible = { allowLocalhost: true };
    const url = "https://spog.dev.localhost:23090/one";
    for (const ip of ["127.0.0.1", "127.0.1.1", "::1", "::ffff:7f00:1"]) {
      assert.equal(isAgentConnectionAllowed(url, ip, eligible).ok, true, ip);
      assert.equal(isAgentConnectionAllowed(url, ip).ok, false, ip);
    }
    for (const ip of [undefined, "", "10.0.0.5", "192.168.1.10", "93.184.215.14", "fd00::1"]) {
      const verdict = isAgentConnectionAllowed(url, ip, eligible);
      assert.equal(verdict.ok, false, String(ip));
      assert.match(verdict.error, /did not connect to a loopback address/);
    }
  });
});

describe("browserUrlPolicy — loopback preview URLs", () => {
  it("recognizes http(s) loopback names, including *.localhost", () => {
    for (const url of [
      "http://localhost:5173/",
      "https://127.0.0.1/",
      "http://[::1]:8080/",
      "https://spog.dev.localhost:23090/one",
    ]) {
      assert.equal(isLoopbackPreviewUrl(url), true, url);
    }
    for (const url of [
      "ws://spog.dev.localhost/",
      "file:///etc/hosts",
      "http://app.localhost./",
      "http://a..localhost/",
      "http://lvh.me/",
      "http://192.168.1.1/",
      "not a url",
      undefined,
    ]) {
      assert.equal(isLoopbackPreviewUrl(url), false, String(url));
    }
  });
});

describe("browserUrlPolicy — the Mac's own loopback (allowLoopback, Mac Chrome only)", () => {
  const dns = {
    "fastpass.authenticatorlocalprod.com": ["127.0.0.1"],
    "127.0.0.1.nip.io": ["127.0.0.1"],
    "v6.example": ["::1"],
    "10.0.0.1.nip.io": ["10.0.0.1"],
    "mixed.example": ["127.0.0.1", "10.0.0.1"],
    "half.example": ["127.0.0.1", "93.184.215.14"],
  };
  const resolveHost = async (hostname) => dns[hostname] ?? [];

  it("allows loopback names and every loopback literal, and nothing else private", () => {
    for (const url of [
      "http://localhost:3000/",
      "http://127.0.0.1:65151/",
      "http://127.0.0.2/",
      "http://127.255.255.254/",
      "http://[::1]/",
      "http://[::ffff:127.0.0.1]/",
      "http://app.localhost/",
    ]) {
      assert.deepEqual(isAgentNavigationAllowed(url, { allowLoopback: true }), { ok: true }, url);
      // The in-app browser, without it, is unchanged.
      assert.equal(isAgentNavigationAllowed(url).ok, false, url);
    }
    for (const url of [
      "http://10.0.0.1/",
      "http://172.16.0.1/",
      "http://192.168.1.1/",
      "http://169.254.169.254/",
      "http://100.64.0.1/",
      "http://0.0.0.0/",
      "http://[fe80::1]/",
      "http://[fc00::1]/",
    ]) {
      assert.equal(isAgentNavigationAllowed(url, { allowLoopback: true }).ok, false, url);
    }
  });

  it("takes an absolute name's trailing dot as the same loopback name", async () => {
    for (const url of ["http://localhost.:3000/", "http://app.localhost.:3000/"]) {
      assert.deepEqual(isAgentNavigationAllowed(url, { allowLoopback: true }), { ok: true }, url);
      // oxlint-disable-next-line no-await-in-loop -- one name at a time
      const verdict = await checkAgentNavigation(url, { allowLoopback: true, resolveHost });
      assert.deepEqual(verdict, { ok: true }, url);
      // The in-app browser's verdicts are its own.
      assert.equal(isAgentNavigationAllowed(url).ok, false, url);
    }
    const loopback = { allowLoopback: true };
    assert.deepEqual(isAgentConnectionAllowed("http://localhost./", undefined, loopback), {
      ok: true,
    });
    assert.deepEqual(isAgentConnectionAllowed("http://app.localhost./", "127.0.0.1", loopback), {
      ok: true,
    });
    // `app.localhost.` must land on loopback too.
    assert.equal(
      isAgentConnectionAllowed("http://app.localhost./", "10.0.0.1", loopback).ok,
      false,
    );
  });

  it("allows a name whose every address is loopback, and refuses one that mixes in others", async () => {
    for (const url of [
      "https://fastpass.authenticatorlocalprod.com:65151/",
      "http://127.0.0.1.nip.io/",
      "http://v6.example/",
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- one name at a time
      const verdict = await checkAgentNavigation(url, { allowLoopback: true, resolveHost });
      assert.deepEqual(verdict, { ok: true }, url);
      // oxlint-disable-next-line no-await-in-loop -- the in-app browser, unchanged
      assert.equal((await checkAgentNavigation(url, { resolveHost })).ok, false, url);
    }
    for (const url of [
      "http://10.0.0.1.nip.io/",
      "http://mixed.example/",
      "http://half.example/",
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- one name at a time
      const verdict = await checkAgentNavigation(url, { allowLoopback: true, resolveHost });
      assert.equal(verdict.ok, false, url);
    }
  });

  it("allows a connection to loopback under any name, and to no other private address", () => {
    for (const ip of ["127.0.0.1", "127.0.0.9", "::1", "::ffff:127.0.0.1"]) {
      assert.deepEqual(
        isAgentConnectionAllowed("https://fastpass.authenticatorlocalprod.com/", ip, {
          allowLoopback: true,
        }),
        { ok: true },
        ip,
      );
      assert.equal(isAgentConnectionAllowed("https://public.example/", ip).ok, false, ip);
    }
    for (const ip of ["10.0.0.1", "192.168.1.9", "169.254.169.254", "100.64.0.1", "fe80::1"]) {
      assert.equal(
        isAgentConnectionAllowed("https://public.example/", ip, { allowLoopback: true }).ok,
        false,
        ip,
      );
    }
    // `*.localhost` still has to land on loopback.
    assert.equal(
      isAgentConnectionAllowed("http://app.localhost/", "10.0.0.1", { allowLoopback: true }).ok,
      false,
    );
  });
});

describe("browserUrlPolicy — direct-only proxy results", () => {
  it("accepts only results whose every entry is DIRECT", () => {
    for (const result of ["DIRECT", " direct ", "DIRECT;DIRECT", "DIRECT;"]) {
      assert.equal(isDirectOnly(result), true, result);
    }
    for (const result of ["", undefined, ";", "PROXY a:3128", "DIRECT; PROXY a:3128", "BOGUS"]) {
      assert.equal(isDirectOnly(result), false, String(result));
    }
  });
});

describe("browserUrlPolicy — proxy address matching", () => {
  it("lists the proxy hosts of a PAC-style result", () => {
    assert.deepEqual(
      proxyHosts("PROXY proxy.corp:3128;SOCKS5 [::1]:1080; HTTPS 10.0.0.2:443 ;DIRECT"),
      ["proxy.corp", "::1", "10.0.0.2"],
    );
    assert.deepEqual(proxyHosts("DIRECT"), []);
  });

  const resolveHost = async (hostname) => ({ "proxy.corp": ["10.0.0.2"] })[hostname] ?? [];

  it("accepts an internal address only when it is a listed proxy's IP", async () => {
    const pac = "PROXY proxy.corp:3128; DIRECT";
    // Address-only match: the proxy's IP counts even if the proxy didn't carry
    // the request (the documented limit on isProxyAddress).
    const [proxyIp, directFallback, mappedForm, noAddress] = await Promise.all([
      isProxyAddress("10.0.0.2", pac, resolveHost),
      isProxyAddress("127.0.0.1", pac, resolveHost), // DIRECT fallback to loopback
      isProxyAddress("::ffff:a00:2", "PROXY 10.0.0.2:3128", resolveHost),
      isProxyAddress(undefined, pac, resolveHost),
    ]);
    assert.deepEqual([proxyIp, directFallback, mappedForm, noAddress], [true, false, true, false]);
    assert.equal(await isProxyAddress("10.0.0.2", "DIRECT", resolveHost), false);
  });
});

describe("browserUrlPolicy — refused loopback ports", () => {
  const refused = new Map([[6767, "open window"]]);
  const refusedPorts = { has: (port) => refused.has(port) };

  it("refuses a refused port under each loopback name, even with allowLocalhost", () => {
    for (const url of [
      "http://localhost:6767/",
      "http://127.0.0.1:6767/?prompt=hi",
      "http://[::1]:6767/",
      "http://app.localhost:6767/",
    ]) {
      const verdict = isAgentNavigationAllowed(url, {
        allowLocalhost: true,
        refusedLoopbackPorts: refusedPorts,
      });
      assert.equal(verdict.ok, false, url);
      assert.match(verdict.error, /is an Omnigent server, which browser views cannot open/, url);
    }
  });

  it("matches the default port of the scheme", () => {
    const ports = { has: (port) => port === 80 };
    assert.equal(
      isAgentNavigationAllowed("http://127.0.0.1/", {
        allowLocalhost: true,
        refusedLoopbackPorts: ports,
      }).ok,
      false,
    );
    assert.equal(
      isAgentNavigationAllowed("https://127.0.0.1/", {
        allowLocalhost: true,
        refusedLoopbackPorts: ports,
      }).ok,
      true,
    );
  });

  it("keeps other loopback ports open, such as a dev server", () => {
    assert.deepEqual(
      isAgentNavigationAllowed("http://localhost:5173/", {
        allowLocalhost: true,
        refusedLoopbackPorts: refusedPorts,
      }),
      { ok: true },
    );
  });

  it("refuses the port at the DNS-aware check and the connected-address check", async () => {
    const verdict = await checkAgentNavigation("http://localhost:6767/", {
      allowLocalhost: true,
      refusedLoopbackPorts: refusedPorts,
      resolveHost: async () => ["127.0.0.1"],
    });
    assert.equal(verdict.ok, false);
    const connection = isAgentConnectionAllowed("http://localhost:6767/", "127.0.0.1", {
      allowLocalhost: true,
      refusedLoopbackPorts: refusedPorts,
    });
    assert.equal(connection.ok, false);
    assert.match(connection.error, /is an Omnigent server/);
  });
});

describe("browserUrlPolicy — this machine's own interface addresses", () => {
  // 93.184.216.10 is a public address that this machine holds, e.g. on a LAN-facing NIC.
  const own = { has: (address) => address === "93.184.216.10" };

  it("refuses an own address that is not otherwise internal", () => {
    assert.equal(
      isAgentNavigationAllowed("http://93.184.216.10:6767/", { ownAddresses: own }).ok,
      false,
    );
    assert.equal(isAgentNavigationAllowed("http://93.184.216.10:6767/").ok, true);
  });

  it("refuses a connection that reached an own address", () => {
    assert.equal(
      isAgentConnectionAllowed("https://example.com/", "93.184.216.10", { ownAddresses: own }).ok,
      false,
    );
    assert.equal(isAgentConnectionAllowed("https://example.com/", "93.184.216.10").ok, true);
  });

  it("refuses a name that resolves to an own address", async () => {
    const verdict = await checkAgentNavigation("https://example.com/", {
      ownAddresses: own,
      resolveHost: async () => ["93.184.216.10"],
    });
    assert.equal(verdict.ok, false);
  });

  it("keeps the localhost prompt for loopback literals that are also this machine's addresses", () => {
    const withLoopback = {
      has: (address) => own.has(address) || address === "127.0.0.1" || address === "::1",
    };
    for (const url of ["http://127.0.0.1:5173/", "http://[::1]:5173/"]) {
      const refused = isAgentNavigationAllowed(url, { ownAddresses: withLoopback });
      assert.equal(refused.ok, false, url);
      assert.equal(refused.localhostBlocked, true, url);
      assert.doesNotMatch(refused.error, /an address of this machine/);
      assert.equal(
        isAgentNavigationAllowed(url, { ownAddresses: withLoopback, allowLocalhost: true }).ok,
        true,
        url,
      );
    }
  });
});

describe("browserUrlPolicy — Mac Chrome path and refused ports", () => {
  it("opens an Omnigent server port on the allowLoopback path, which passes no refused ports", () => {
    assert.equal(
      isAgentNavigationAllowed("http://127.0.0.1:6767/", { allowLoopback: true }).ok,
      true,
    );
  });
});
