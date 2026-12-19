// Stand-in Okta FastPass sign-in for desktop e2e runs. One HTTPS server plays
// both the app's sign-in gate and the IdP page; a 127.0.0.1 server plays the
// Okta Verify loopback endpoint and can be started or stopped mid-journey.
"use strict";

const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const os = require("node:os");
const path = require("node:path");
const { execFileSync } = require("node:child_process");

const OKTA_VERIFY_LAUNCH_URL = "com-okta-authenticator:/deviceChallenge?challengeRequest=stand-in";
const SESSION_COOKIE = "stand_in_session";

function selfSignedCertificate(hosts) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "okta-stand-in-tls-"));
  const keyPath = path.join(dir, "key.pem");
  const certPath = path.join(dir, "cert.pem");
  execFileSync(
    "openssl",
    [
      "req",
      "-x509",
      "-newkey",
      "rsa:2048",
      "-nodes",
      "-days",
      "1",
      "-subj",
      "/CN=stand-in",
      "-addext",
      `subjectAltName=${hosts.map((host) => `DNS:${host}`).join(",")}`,
      "-keyout",
      keyPath,
      "-out",
      certPath,
    ],
    { stdio: "ignore" },
  );
  return { key: fs.readFileSync(keyPath), cert: fs.readFileSync(certPath) };
}

function listen(server, host) {
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, host, () => resolve(server.address().port));
  });
}

/**
 * Okta Verify's loopback endpoint. The port is fixed on first start so the
 * page's probe URL stays valid; `start()` stands in for the app launching.
 */
function createOktaVerifyStub() {
  const requests = [];
  let server = null;
  let port = 0;
  return {
    requests,
    get port() {
      return port;
    },
    get running() {
      return server !== null;
    },
    async start() {
      if (server) return port;
      server = http.createServer((req, res) => {
        requests.push({
          at: Date.now(),
          method: req.method,
          url: req.url,
          origin: req.headers.origin,
        });
        res.writeHead(req.method === "OPTIONS" ? 204 : 200, {
          "Access-Control-Allow-Origin": req.headers.origin ?? "*",
          "Access-Control-Allow-Private-Network": "true",
          "Access-Control-Allow-Headers": "*",
          "Content-Type": "application/json",
        });
        res.end(req.method === "OPTIONS" ? undefined : JSON.stringify({ status: "verified" }));
      });
      try {
        port = await new Promise((resolve, reject) => {
          server.once("error", reject);
          server.listen(port, "127.0.0.1", () => resolve(server.address().port));
        });
      } catch (error) {
        server = null;
        throw error;
      }
      return port;
    },
    async stop() {
      if (!server) return;
      const closing = server;
      server = null;
      closing.closeAllConnections?.();
      await new Promise((resolve) => {
        closing.close(() => resolve());
      });
    },
  };
}

function oktaPage({ probeUrl, returnUrl }) {
  return `<!doctype html>
<html><head><meta charset="utf-8"><title>Okta sign-in (stand-in)</title>
<meta name="color-scheme" content="light">
<style>body{font:16px system-ui;margin:48px;max-width:560px;background:#fff;color:#111}h1{font-size:24px}
#step{font-size:20px;font-weight:600}button{font-size:16px;padding:8px 16px}</style></head>
<body>
<h1>Okta sign-in (stand-in)</h1>
<p id="lna">Local network access: checking…</p>
<p id="step" data-testid="okta-step">Verifying with Okta Verify…</p>
<button id="open" data-testid="open-okta-verify" hidden>Open Okta Verify</button>
<script>
const probeUrl = ${JSON.stringify(probeUrl)};
const launchUrl = ${JSON.stringify(OKTA_VERIFY_LAUNCH_URL)};
const returnUrl = ${JSON.stringify(returnUrl)};
const step = document.getElementById("step");
const openButton = document.getElementById("open");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function localNetworkState() {
  for (const name of ["loopback-network", "local-network-access"]) {
    try { return (await navigator.permissions.query({ name })).state; } catch {}
  }
  return "unsupported";
}
async function probe() {
  try {
    const response = await fetch(probeUrl, { cache: "no-store", signal: AbortSignal.timeout(2000) });
    return response.ok;
  } catch { return false; }
}
async function poll(ms) {
  const deadline = Date.now() + ms;
  while (Date.now() < deadline) {
    if (await probe()) return true;
    await sleep(500);
  }
  return false;
}
function signedIn() {
  step.textContent = "Signed in with Okta Verify";
  openButton.hidden = true;
  setTimeout(() => { location.href = returnUrl; }, 1500);
}
async function launchOktaVerify() {
  openButton.hidden = true;
  step.textContent = "Opening Okta Verify…";
  location.href = launchUrl;
  if (await poll(10000)) return signedIn();
  step.textContent = "Okta Verify did not respond";
  openButton.hidden = false;
}
openButton.addEventListener("click", () => { void launchOktaVerify(); });
(async () => {
  document.getElementById("lna").textContent = "Local network access: " + (await localNetworkState());
  if (await probe()) return signedIn();
  await launchOktaVerify();
})();
</script></body></html>`;
}

/**
 * Serve `appHost` (redirects to the IdP until signed in) and `idpHost` (the
 * FastPass page) over one HTTPS listener. Callers map both hosts to `port`.
 */
async function startFakeOktaFastPass({ appHost, idpHost, oktaVerify }) {
  const requests = [];
  const server = https.createServer(selfSignedCertificate([appHost, idpHost]), (req, res) => {
    const host = (req.headers.host ?? "").split(":")[0];
    const url = new URL(req.url, `https://${host}`);
    requests.push({ at: Date.now(), host, path: url.pathname });
    if (host === appHost) {
      if (url.pathname === "/callback") {
        res.writeHead(302, {
          "Set-Cookie": `${SESSION_COOKIE}=signed-in; Path=/; Secure; HttpOnly`,
          Location: "/",
        });
        return res.end();
      }
      if (url.pathname !== "/") {
        res.writeHead(404);
        return res.end();
      }
      if ((req.headers.cookie ?? "").includes(`${SESSION_COOKIE}=signed-in`)) {
        res.writeHead(200, { "Content-Type": "text/html" });
        return res.end(
          '<!doctype html><title>Omnigent (stand-in app)</title><body style="background:#fff;color:#111;font:16px system-ui;margin:48px"><h1 data-testid="app-signed-in">Signed in to the stand-in app</h1>',
        );
      }
      res.writeHead(302, { Location: `https://${idpHost}/signin` });
      return res.end();
    }
    if (host === idpHost && url.pathname === "/signin") {
      res.writeHead(200, { "Content-Type": "text/html", "Cache-Control": "no-store" });
      return res.end(
        oktaPage({
          probeUrl: `http://127.0.0.1:${oktaVerify.port}/probe`,
          returnUrl: `https://${appHost}/callback`,
        }),
      );
    }
    res.writeHead(404);
    return res.end();
  });
  const port = await listen(server, "127.0.0.1");
  return {
    port,
    requests,
    appUrl: `https://${appHost}/`,
    close: () =>
      new Promise((resolve) => {
        server.closeAllConnections?.();
        server.close(() => resolve());
      }),
  };
}

module.exports = {
  OKTA_VERIFY_LAUNCH_URL,
  createOktaVerifyStub,
  startFakeOktaFastPass,
};
