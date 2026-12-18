"use strict";

// POC: Electron main's Mac Chrome surface for the web app. One Mac Chrome per
// server (shared profile), one tab per session, a local viewer per Chrome
// browser tab, the agent's actions on the session's tab, a one-time consent
// per session, and a headed sign-in window on the shared profile.

const fs = require("node:fs");
const path = require("node:path");
const { randomUUID } = require("node:crypto");
const { createMacChromeOwners } = require("./macChrome");
const { attachMacChromeViewer } = require("./macChromeViewer");
const { MacChromePageContents, createMacChromeAgent } = require("./macChromeAgent");

const MAC_CHROME_BRIDGE_VERSION = 1;
const DEFAULT_SIGN_IN_URL = "https://accounts.google.com/";

function readJsonFile(file) {
  try {
    return JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    return null;
  }
}

function writeJsonFile(file, value) {
  fs.writeFileSync(file, JSON.stringify(value, null, 2), { mode: 0o600 });
}

function registerMacChromeIpc({ ipcMain, app, dialog, BrowserWindow, MessageChannelMain, log }) {
  const userDataPath = app.getPath("userData");
  const owners = createMacChromeOwners({ userDataPath, log });
  const deviceFile = path.join(userDataPath, "mac-chrome-device.json");
  const consentFile = path.join(userDataPath, "mac-chrome-consent.json");
  // Per Chrome connection: session id → its tab, and tab → the agent's attached page.
  const tabsByConnection = new WeakMap();
  const agentsByConnection = new WeakMap();

  function deviceId() {
    const saved = readJsonFile(deviceFile)?.id;
    if (typeof saved === "string" && /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(saved))
      return saved;
    const id = `mac-${randomUUID()}`;
    writeJsonFile(deviceFile, { id });
    return id;
  }

  function serverOf(event) {
    const url = event.senderFrame?.url || event.sender.getURL();
    const { protocol, origin } = new URL(url);
    if (protocol !== "http:" && protocol !== "https:") throw new Error("Not a server window");
    return origin;
  }

  const ownerFor = (server) => owners.get({ server, user: "default" });

  async function sessionTarget(owner, sessionId, { fresh = false } = {}) {
    const connection = await owner.ensure();
    let tabs = tabsByConnection.get(connection);
    if (!tabs) {
      tabs = { bySession: new Map(), startTabUsed: false };
      tabsByConnection.set(connection, tabs);
    }
    if (fresh) tabs.bySession.delete(sessionId);
    let pending = tabs.bySession.get(sessionId);
    if (!pending) {
      pending = (async () => {
        // Chrome's own start tab goes to the first session, so no tab sits unused.
        if (!tabs.startTabUsed) {
          tabs.startTabUsed = true;
          const { targetInfos = [] } = await connection.send("Target.getTargets");
          const start = targetInfos.find((target) => target.type === "page");
          if (start) return start.targetId;
        }
        return (await connection.send("Target.createTarget", { url: "about:blank" })).targetId;
      })();
      tabs.bySession.set(sessionId, pending);
      pending.catch(() => tabs.bySession.delete(sessionId));
    }
    return { connection, targetId: await pending };
  }

  async function sessionAgent(owner, sessionId) {
    for (const fresh of [false, true]) {
      // oxlint-disable-next-line no-await-in-loop -- a closed tab is replaced once
      const { connection, targetId } = await sessionTarget(owner, sessionId, { fresh });
      let agents = agentsByConnection.get(connection);
      if (!agents) {
        agents = new Map();
        agentsByConnection.set(connection, agents);
      }
      let pending = agents.get(targetId);
      if (!pending) {
        pending = (async () => {
          const page = await connection.attachToTarget(targetId);
          page.on("detach", () => agents.delete(targetId));
          const contents = new MacChromePageContents(page);
          await contents.init();
          return createMacChromeAgent(contents);
        })();
        agents.set(targetId, pending);
        pending.catch(() => agents.delete(targetId));
      }
      try {
        // oxlint-disable-next-line no-await-in-loop -- a closed tab is replaced once
        return await pending;
      } catch (error) {
        if (fresh) throw error;
      }
    }
    throw new Error("unreachable");
  }

  ipcMain.handle("omnigent:mac-chrome:device-id", () => deviceId());

  ipcMain.handle("omnigent:mac-chrome:viewer-attach", async (event, args) => {
    const sessionId = String(args?.sessionId ?? "");
    if (!sessionId) throw new Error("sessionId is required");
    const owner = ownerFor(serverOf(event));
    for (const fresh of [false, true]) {
      // oxlint-disable-next-line no-await-in-loop -- a closed tab is replaced once
      const { connection, targetId } = await sessionTarget(owner, sessionId, { fresh });
      const { port1, port2 } = new MessageChannelMain();
      const release = owner.hold();
      try {
        // oxlint-disable-next-line no-await-in-loop -- a closed tab is replaced once
        await attachMacChromeViewer({ connection, targetId, port: port1, log, onClose: release });
      } catch (error) {
        release();
        port1.close();
        if (fresh) throw error;
        continue;
      }
      const attachId = randomUUID();
      event.sender.postMessage("omnigent:mac-chrome-viewer-port", { attachId }, [port2]);
      return { attachId };
    }
    throw new Error("unreachable");
  });

  // Asked before the claim: a claimed action can't go back to the embedded browser.
  ipcMain.handle("omnigent:mac-chrome:consent", async (event, args) => {
    const sessionId = String(args?.sessionId ?? "");
    const key = `${serverOf(event)}|${sessionId}`;
    const saved = readJsonFile(consentFile) ?? {};
    if (saved[key] === true) return true;
    if (saved[key] === false || args?.ask === false) return false;
    // POC: unattended demo runs can't click a native dialog.
    if (process.env.OMNIGENT_MAC_CHROME_POC_AUTO_CONSENT === "1") {
      log(`Mac Chrome: auto-consent for ${key} (OMNIGENT_MAC_CHROME_POC_AUTO_CONSENT)`);
      writeJsonFile(consentFile, { ...saved, [key]: true });
      return true;
    }
    const window = BrowserWindow.fromWebContents(event.sender) ?? undefined;
    const { response } = await dialog.showMessageBox(window, {
      type: "question",
      buttons: ["Allow", "Use the embedded browser"],
      defaultId: 0,
      cancelId: 1,
      message: "Let this session's agent use your Mac's Chrome?",
      detail:
        "It acts in Omnigent's own Chrome on this Mac, signed in as you on the sites you signed in to there. You can watch it in the session's Chrome browser tab.",
    });
    const allowed = response === 0;
    writeJsonFile(consentFile, { ...saved, [key]: allowed });
    return allowed;
  });

  ipcMain.handle("omnigent:mac-chrome:agent", async (event, args) => {
    const sessionId = String(args?.sessionId ?? "");
    const deadlineAt = Number(args?.deadlineAt) || Date.now() + 28000;
    const owner = ownerFor(serverOf(event));
    owner.touch();
    const startedAt = Date.now();
    // POC: per-operation time on the Mac, for the latency report.
    const timed = (result) => {
      log(
        `Mac Chrome agent ${args?.op}${args?.action ? `:${args.action}` : ""} ${Date.now() - startedAt} ms ok=${result?.ok}`,
      );
      return result;
    };
    try {
      const agent = await sessionAgent(owner, sessionId);
      switch (args?.op) {
        case "navigate":
          return timed(await agent.navigate(String(args.url ?? ""), { deadlineAt }));
        case "screenshot":
          return timed(await agent.screenshot());
        case "perform":
          return timed(
            await agent.perform(String(args.action ?? ""), args.params ?? {}, { deadlineAt }),
          );
        default:
          return { ok: false, error: `Unknown Mac Chrome operation ${String(args?.op)}` };
      }
    } catch (error) {
      return { ok: false, error: error?.message ?? String(error) };
    }
  });

  async function signIn(owner, url) {
    const connection = await owner.signInHeaded(url);
    // Closing the last window doesn't quit Chrome on macOS: stop it then, so the next use is headless.
    await connection.send("Target.setDiscoverTargets", { discover: true });
    connection.on("event", (method) => {
      if (method !== "Target.targetDestroyed") return;
      connection
        .send("Target.getTargets")
        .then(({ targetInfos = [] }) => {
          if (!targetInfos.some((target) => target.type === "page")) {
            log("Mac Chrome sign-in window closed; going back to headless");
            void owner.stop("signed_in");
          }
        })
        .catch(() => {});
    });
  }

  ipcMain.handle("omnigent:mac-chrome:sign-in", async (event, args) => {
    const url =
      typeof args?.url === "string" && /^https:\/\//.test(args.url)
        ? args.url
        : DEFAULT_SIGN_IN_URL;
    try {
      await signIn(ownerFor(serverOf(event)), url);
      return { ok: true };
    } catch (error) {
      return { ok: false, error: error?.message ?? String(error) };
    }
  });

  ipcMain.handle("omnigent:mac-chrome:version", () => MAC_CHROME_BRIDGE_VERSION);

  return {
    quitAll: () => owners.quitAll(),
    signInFocused(window) {
      const url = window?.webContents?.getURL();
      if (!url || !/^https?:/.test(url)) return;
      signIn(ownerFor(new URL(url).origin), DEFAULT_SIGN_IN_URL).catch((error) =>
        log(`Mac Chrome sign-in: ${error.message}`),
      );
    },
  };
}

module.exports = { MAC_CHROME_BRIDGE_VERSION, registerMacChromeIpc };
