// Stand-in for an Omnigent server deployed as a Databricks App, for desktop e2e
// runs. One HTTPS server answers for three hosts: the App front door, which
// proxies a local Omnigent server once signed in; the workspace OAuth hop; and a
// company IdP whose device-trust policy accepts only the managed system browser.

"use strict";

const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const net = require("node:net");
const path = require("node:path");
const { spawnSync } = require("node:child_process");

const APPS_DOMAIN = "databricksapps.com";
const WORKSPACE_DOMAIN = "databricks.com";
/** User agent of fixtures/fakeSystemBrowser.cjs, standing in for a managed browser. */
const MANAGED_BROWSER = "fake-system-browser";
const APP_COOKIE = "standin-app-session";
const WORKSPACE_COOKIE = "standin-workspace-session";

/** Whether `openssl` can mint the stand-in certificate. */
function opensslAvailable() {
  try {
    return spawnSync("openssl", ["version"], { stdio: "ignore" }).status === 0;
  } catch {
    return false;
  }
}

function selfSignedCertificate(dir, hosts) {
  const keyPath = path.join(dir, "standin-key.pem");
  const certPath = path.join(dir, "standin-cert.pem");
  const result = spawnSync(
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
      `/CN=${hosts[0]}`,
      "-addext",
      `subjectAltName=${hosts.map((host) => `DNS:${host}`).join(",")}`,
      "-keyout",
      keyPath,
      "-out",
      certPath,
    ],
    { stdio: ["ignore", "ignore", "pipe"] },
  );
  if (result.status !== 0) throw new Error(`openssl failed: ${result.stderr}`);
  return { key: fs.readFileSync(keyPath), cert: fs.readFileSync(certPath), certPath };
}

function cookiesOf(req) {
  return Object.fromEntries(
    (req.headers.cookie ?? "")
      .split(";")
      .map((pair) => pair.trim().split("="))
      .filter(([name]) => name),
  );
}

function redirect(res, location, headers = {}) {
  res.writeHead(302, { Location: location, ...headers });
  res.end();
}

function rejectionPage(retryUrl) {
  return `<!doctype html><html><head><title>Sign in</title></head>
<body style="margin: 0; min-height: 100vh; background: #fff; color: #1b1b1b; font-family: sans-serif; text-align: center; padding-top: 80px">
<p>Example Company</p>
<h1>Your device doesn't meet the security requirements</h1>
<p>You must be on a Managed Chrome Profile</p>
<a href="${retryUrl}">Back to sign in</a>
</body></html>`;
}

/**
 * @param {{ upstream: string, dir: string, email?: string }} options
 *   `upstream` is the Omnigent server the App front door proxies to.
 * @returns {Promise<{ appUrl: string, appHost: string, workspaceHost: string,
 *   idpHost: string, idpOrigin: string, hosts: string[], port: number,
 *   certPath: string, idpRequests: Array<{ userAgent: string, accepted: boolean }>,
 *   proxiedRequests: () => number, close: () => Promise<void> }>}
 */
async function startFakeDatabricksApp({ upstream, dir, email = "desktop-user@example.test" }) {
  const appHost = ["omnigent-standin-1234567890", "aws", APPS_DOMAIN].join(".");
  const workspaceHost = ["standin-workspace", "cloud", WORKSPACE_DOMAIN].join(".");
  const idpHost = "sso.example.test";
  const hosts = [appHost, workspaceHost, idpHost];
  const { key, cert, certPath } = selfSignedCertificate(dir, hosts);
  const upstreamUrl = new URL(upstream);
  const appSessions = new Set();
  const workspaceSessions = new Set();
  const bearerTokens = new Set();
  const codes = new Map();
  const tickets = new Set();
  const idpRequests = [];
  let proxied = 0;
  const token = () => crypto.randomBytes(16).toString("hex");

  const signedInToApp = (req) => {
    const bearer = /^Bearer (.+)$/.exec(req.headers.authorization ?? "")?.[1];
    return appSessions.has(cookiesOf(req)[APP_COOKIE]) || bearerTokens.has(bearer);
  };

  const upstreamHeaders = (req) => {
    const headers = { ...req.headers, "x-forwarded-email": email, "x-forwarded-proto": "https" };
    delete headers.authorization;
    return headers;
  };

  function proxyToOmnigent(req, res) {
    proxied += 1;
    const forward = http.request(
      {
        host: upstreamUrl.hostname,
        port: upstreamUrl.port,
        method: req.method,
        path: req.url,
        headers: upstreamHeaders(req),
      },
      (response) => {
        res.writeHead(response.statusCode, response.headers);
        response.pipe(res);
      },
    );
    forward.on("error", () => {
      if (!res.headersSent) res.writeHead(502);
      res.end();
    });
    req.pipe(forward);
  }

  function handleApp(req, res, url) {
    if (url.pathname === "/.auth/callback") {
      const state = url.searchParams.get("state") ?? "/";
      if (!codes.delete(url.searchParams.get("code"))) {
        res.writeHead(400, { "Content-Type": "text/plain" });
        res.end("invalid code");
        return;
      }
      const sessionId = token();
      appSessions.add(sessionId);
      redirect(res, state.startsWith("/") ? state : "/", {
        "Set-Cookie": `${APP_COOKIE}=${sessionId}; Path=/; Secure; HttpOnly; SameSite=Lax`,
      });
      return;
    }
    if (signedInToApp(req)) {
      proxyToOmnigent(req, res);
      return;
    }
    const authorize = new URL(`https://${workspaceHost}/oidc/oauth2/v2.0/authorize`);
    authorize.searchParams.set("client_id", "standin-app");
    authorize.searchParams.set("redirect_uri", `https://${appHost}/.auth/callback`);
    authorize.searchParams.set("response_type", "code");
    authorize.searchParams.set("scope", "openid");
    authorize.searchParams.set("state", `${url.pathname}${url.search}`);
    redirect(res, authorize.toString());
  }

  function handleWorkspace(req, res, url) {
    if (url.pathname === "/oidc/oauth2/v2.0/authorize" || url.pathname === "/oidc/v1/authorize") {
      if (!workspaceSessions.has(cookiesOf(req)[WORKSPACE_COOKIE])) {
        const sso = new URL(`https://${idpHost}/sso`);
        sso.searchParams.set("return_to", url.toString());
        redirect(res, sso.toString());
        return;
      }
      const code = token();
      codes.set(code, true);
      const back = new URL(url.searchParams.get("redirect_uri"));
      back.searchParams.set("code", code);
      back.searchParams.set("state", url.searchParams.get("state") ?? "");
      redirect(res, back.toString());
      return;
    }
    if (url.pathname === "/sso/callback" && tickets.delete(url.searchParams.get("ticket"))) {
      const sessionId = token();
      workspaceSessions.add(sessionId);
      redirect(res, url.searchParams.get("return_to"), {
        "Set-Cookie": `${WORKSPACE_COOKIE}=${sessionId}; Path=/; Secure; HttpOnly; SameSite=Lax`,
      });
      return;
    }
    if (req.method === "POST" && url.pathname === "/oidc/v1/token") {
      let body = "";
      req.on("data", (chunk) => {
        body += chunk;
      });
      req.on("end", () => {
        const form = new URLSearchParams(body);
        const granted =
          form.get("grant_type") === "refresh_token" || codes.delete(form.get("code") ?? "");
        if (!granted) {
          res.writeHead(400, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ error: "invalid_grant" }));
          return;
        }
        const accessToken = token();
        bearerTokens.add(accessToken);
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({
            access_token: accessToken,
            refresh_token: token(),
            token_type: "Bearer",
            expires_in: 3600,
          }),
        );
      });
      return;
    }
    res.writeHead(404);
    res.end();
  }

  function handleIdp(req, res, url) {
    const userAgent = req.headers["user-agent"] ?? "";
    const accepted = userAgent.includes(MANAGED_BROWSER);
    idpRequests.push({ userAgent, accepted });
    const returnTo = url.searchParams.get("return_to") ?? "";
    if (!accepted) {
      res.writeHead(200, { "Content-Type": "text/html" });
      res.end(rejectionPage(`/sso?return_to=${encodeURIComponent(returnTo)}`));
      return;
    }
    const ticket = token();
    tickets.add(ticket);
    const callback = new URL(`https://${workspaceHost}/sso/callback`);
    callback.searchParams.set("ticket", ticket);
    callback.searchParams.set("return_to", returnTo);
    redirect(res, callback.toString());
  }

  const server = https.createServer({ key, cert }, (req, res) => {
    const host = (req.headers.host ?? "").split(":")[0];
    const url = new URL(req.url, `https://${host}`);
    if (host === appHost) handleApp(req, res, url);
    else if (host === workspaceHost) handleWorkspace(req, res, url);
    else if (host === idpHost) handleIdp(req, res, url);
    else {
      res.writeHead(421);
      res.end();
    }
  });

  server.on("upgrade", (req, socket, head) => {
    if ((req.headers.host ?? "").split(":")[0] !== appHost || !signedInToApp(req)) {
      socket.destroy();
      return;
    }
    const upstreamSocket = net.connect(Number(upstreamUrl.port), upstreamUrl.hostname, () => {
      const headers = Object.entries(upstreamHeaders(req))
        .map(([name, value]) => `${name}: ${value}`)
        .join("\r\n");
      upstreamSocket.write(`${req.method} ${req.url} HTTP/1.1\r\n${headers}\r\n\r\n`);
      upstreamSocket.write(head);
      upstreamSocket.pipe(socket);
      socket.pipe(upstreamSocket);
    });
    upstreamSocket.on("error", () => socket.destroy());
    socket.on("error", () => upstreamSocket.destroy());
  });

  await new Promise((resolve) => {
    server.listen(0, "127.0.0.1", resolve);
  });
  return {
    appUrl: `https://${appHost}/`,
    appHost,
    workspaceHost,
    idpHost,
    idpOrigin: `https://${idpHost}`,
    hosts,
    port: server.address().port,
    certPath,
    idpRequests,
    proxiedRequests: () => proxied,
    close: () =>
      new Promise((resolve) => {
        server.closeAllConnections();
        server.close(() => resolve());
      }),
  };
}

/**
 * Environment for a desktop launch that preloads fixtures/databricksAppNetwork.cjs.
 *
 * @param {{ hosts: string[], port: number, certPath: string }} app
 */
function databricksAppNetworkEnv(app) {
  const noProxy = [process.env.NO_PROXY, ...app.hosts].filter(Boolean).join(",");
  return {
    OMNIGENT_E2E_STANDIN_HOSTS: app.hosts.join(","),
    OMNIGENT_E2E_STANDIN_PORT: String(app.port),
    OMNIGENT_E2E_STANDIN_CERT: app.certPath,
    NO_PROXY: noProxy,
    no_proxy: noProxy,
  };
}

module.exports = {
  MANAGED_BROWSER,
  databricksAppNetworkEnv,
  opensslAvailable,
  startFakeDatabricksApp,
};
