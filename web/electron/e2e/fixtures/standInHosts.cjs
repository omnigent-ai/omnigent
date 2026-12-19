// Preloaded before main.js: resolves OMNIGENT_E2E_STAND_IN_HOSTS to a local
// HTTPS stand-in, trusts its certificate for those hosts only, and records
// permission decisions, OS hand-offs and dialogs without changing them.
// shell.openExternal is recorded instead of launching an OS handler.
"use strict";

const { app, dialog, shell } = require("electron");

const hosts = (process.env.OMNIGENT_E2E_STAND_IN_HOSTS ?? "").split(",").filter(Boolean);
const port = process.env.OMNIGENT_E2E_STAND_IN_PORT;
const RECORDED_PERMISSIONS = new Set([
  "openExternal",
  "local-network-access",
  "local-network",
  "loopback-network",
]);

const events = [];
globalThis.standInEvents = events;
const record = (entry) => events.push({ at: Date.now(), ...entry });

if (hosts.length && port) {
  app.commandLine.appendSwitch(
    "host-resolver-rules",
    hosts.map((host) => `MAP ${host} 127.0.0.1:${port}`).join(","),
  );
  // An environment proxy would otherwise receive the stand-in hosts' requests.
  app.commandLine.appendSwitch("no-proxy-server");
}

app.on("session-created", (session) => {
  session.setCertificateVerifyProc((request, callback) => {
    callback(hosts.includes(request.hostname) ? 0 : -3);
  });
  const setRequestHandler = session.setPermissionRequestHandler.bind(session);
  session.setPermissionRequestHandler = (handler) =>
    setRequestHandler(
      handler &&
        ((contents, permission, callback, details = {}) =>
          handler(
            contents,
            permission,
            (granted) => {
              if (RECORDED_PERMISSIONS.has(permission)) {
                record({
                  event: "permission-request",
                  permission,
                  granted,
                  requestingUrl: details.requestingUrl,
                  externalURL: details.externalURL,
                });
              }
              callback(granted);
            },
            details,
          )),
    );
  const setCheckHandler = session.setPermissionCheckHandler.bind(session);
  session.setPermissionCheckHandler = (handler) =>
    setCheckHandler(
      handler &&
        ((contents, permission, origin, details) => {
          const granted = handler(contents, permission, origin, details);
          if (RECORDED_PERMISSIONS.has(permission)) {
            record({ event: "permission-check", permission, granted, origin });
          }
          return granted;
        }),
    );
});

shell.openExternal = async (url) => {
  record({ event: "shell.openExternal", url });
};

const showMessageBox = dialog.showMessageBox.bind(dialog);
dialog.showMessageBox = (...args) => {
  const options = args.find((arg) => arg && typeof arg === "object" && "message" in arg);
  record({ event: "dialog", message: options?.message, detail: options?.detail });
  return showMessageBox(...args);
};
