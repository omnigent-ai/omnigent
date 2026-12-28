// Preloaded before main.js: routes the fixtures/fakeDatabricksApp.js hosts to its
// local HTTPS server and trusts its certificate for those hosts only, for both
// Chromium (windows) and Node (the main process and the stand-in system browser).
"use strict";

const { app, session } = require("electron");
const fs = require("node:fs");
const tls = require("node:tls");

const hosts = new Set((process.env.OMNIGENT_E2E_STANDIN_HOSTS ?? "").split(",").filter(Boolean));
const port = Number(process.env.OMNIGENT_E2E_STANDIN_PORT);
const certificate = fs.readFileSync(process.env.OMNIGENT_E2E_STANDIN_CERT, "utf8");
const derOf = (pem) => Buffer.from(pem.replace(/-----[^-]+-----|\s/g, ""), "base64");
const standinDer = derOf(certificate);

app.commandLine.appendSwitch(
  "host-resolver-rules",
  [...hosts].map((host) => `MAP ${host} 127.0.0.1:${port}`).join(", "),
);

function trustStandin(target) {
  target.setCertificateVerifyProc((request, callback) => {
    const trusted =
      hosts.has(request.hostname) && derOf(request.certificate.data).equals(standinDer);
    callback(trusted ? 0 : -3);
  });
}
app.on("session-created", trustStandin);
void app.whenReady().then(() => trustStandin(session.defaultSession));

const connect = tls.connect;
tls.connect = function connectToStandin(options, ...rest) {
  const host = typeof options === "object" && options ? options.servername || options.host : null;
  if (!hosts.has(host)) return connect.call(this, options, ...rest);
  return connect.call(
    this,
    { ...options, host: "127.0.0.1", port, servername: host, ca: certificate },
    ...rest,
  );
};
