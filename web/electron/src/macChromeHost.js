"use strict";

// Electron main's shared core for the desktop's Mac Chrome: one Chrome per
// server (macChrome.js) on a shared profile, each session's tabs
// (macChromeTabs.js), this device's id for the server's binding, and the
// per-session consent. The agent's IPC (macChromeAgentIpc.js) and the local
// viewer build on it.

const fs = require("node:fs");
const path = require("node:path");
const { randomUUID } = require("node:crypto");
const { EventEmitter } = require("node:events");
const { CHROME_EXECUTABLE, createMacChromeOwners, readJson, writeJson } = require("./macChrome");
const { MacChromeTabs } = require("./macChromeTabs");
const { createMacChromeConsent } = require("./macChromeConsent");

const DEVICE_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
// The renderer names the user, and each one is a Chrome profile and process of its own.
const MAX_USERS_PER_SERVER = 8;

/**
 * @param {{ userDataPath: string, showConsentDialog: Function, isServerSender: (event) => boolean,
 *   platform?: string, log?: Function, ownerOptions?: object }} options
 */
function createMacChromeHost({
  userDataPath,
  showConsentDialog,
  isServerSender,
  platform = process.platform,
  log = () => {},
  ownerOptions = {},
}) {
  const events = new EventEmitter();
  const owners = createMacChromeOwners({ userDataPath, platform, log, ...ownerOptions });
  const deviceFile = path.join(userDataPath, "mac-chrome-device.json");
  const consent = createMacChromeConsent({
    file: path.join(userDataPath, "mac-chrome-consent.json"),
    showDialog: showConsentDialog,
  });
  const tabsByConnection = new WeakMap();
  let device = null;

  /** This desktop's own id for the server's session binding, minted once. */
  function deviceId() {
    if (device) return device;
    const saved = readJson(deviceFile).id;
    if (typeof saved === "string" && DEVICE_ID_RE.test(saved)) device = saved;
    if (!device) {
      device = `mac-${randomUUID()}`;
      fs.mkdirSync(userDataPath, { recursive: true, mode: 0o700 });
      // Atomic: a torn write would mint a new id, and this Mac's bindings would stop matching.
      writeJson(deviceFile, { id: device });
    }
    return device;
  }

  /** The server origin of a server window's top frame; anything else is refused. */
  function serverOf(event) {
    if (!isServerSender(event)) throw new Error("Only a server window may use the Mac's Chrome");
    if (event.senderFrame && event.senderFrame !== event.sender.mainFrame) {
      throw new Error("Only a server window's own page may use the Mac's Chrome");
    }
    const { protocol, origin } = new URL(event.senderFrame?.url || event.sender.getURL());
    if (protocol !== "http:" && protocol !== "https:") throw new Error("Not a server window");
    return origin;
  }

  const usersByServer = new Map();
  // Each owner's server, for the `connection` event.
  const serverOfOwner = new WeakMap();

  /** The Mac Chrome for one user of a server: each signed-in account has its own profile. */
  function ownerForServer(server, user = "local") {
    let users = usersByServer.get(server);
    if (!users) {
      users = new Set();
      usersByServer.set(server, users);
    }
    if (!users.has(user)) {
      if (users.size >= MAX_USERS_PER_SERVER) {
        const error = new Error(
          "Too many accounts on this server have used the Mac's Chrome; restart the desktop app",
        );
        error.reason = "too_many_users";
        throw error;
      }
      users.add(user);
    }
    const owner = owners.get({ server, user });
    serverOfOwner.set(owner, server);
    return owner;
  }

  /** The Mac Chrome of the sender's server, for the user its page is signed in as. */
  function ownerFor(event, user) {
    return ownerForServer(serverOf(event), user);
  }

  /** Whether Chrome can run here at all, without launching it. */
  function available() {
    if (platform !== "darwin") return { ok: false, reason: "unsupported_platform" };
    const executable = ownerOptions.executablePath ?? CHROME_EXECUTABLE;
    return fs.existsSync(executable) ? { ok: true } : { ok: false, reason: "chrome_not_installed" };
  }

  /**
   * The running Chrome's connection and its tab ownership, launching Chrome if needed. A new
   * connection is announced (`connection`) before anything else uses it, so the agent's hold
   * on new pages and workers is on before the viewer or the user loads a page.
   */
  async function tabsFor(owner) {
    const connection = await owner.ensure();
    let tabs = tabsByConnection.get(connection);
    if (!tabs) {
      tabs = new MacChromeTabs(connection, { log });
      tabsByConnection.set(connection, tabs);
      events.emit("connection", { connection, tabs, server: serverOfOwner.get(owner) });
    }
    await tabs.start();
    return { connection, tabs };
  }

  return {
    available,
    consent,
    deviceId,
    events,
    ownerFor,
    ownerForServer,
    serverOf,
    tabsFor,
    quitAll: () => owners.quitAll(),
  };
}

module.exports = { createMacChromeHost };
