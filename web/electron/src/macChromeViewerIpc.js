"use strict";

// IPC for the Chrome browser tab's Mac Chrome: a local viewer port per pane, and
// the tab's ⋯ menu (sign-in window, Copy from my Chrome, Reset browser) run on
// the desktop instead of a host. Built on the shared Mac Chrome host
// (`macChromeHost.js`), which checks the sender, picks the server's Chrome and
// keeps its per-session tabs.

const { randomUUID } = require("node:crypto");
const { VIEWER_CLOSE, attachMacChromeViewer } = require("./macChromeViewer");
const {
  MacChromeSignInWindow,
  copySignInsToMacChrome,
  previewCopySignInsToMacChrome,
  resetMacChromeProfile,
} = require("./macChromeSignIns");

const VIEWER_PORT_MESSAGE = "omnigent:mac-chrome-viewer-port";
const MAC_CHROME_VIEWER_CHANNELS = Object.freeze({
  attach: "omnigent:mac-chrome:viewer-attach",
  signInStatus: "omnigent:mac-chrome:sign-in-status",
  signInStart: "omnigent:mac-chrome:sign-in-start",
  signInCancel: "omnigent:mac-chrome:sign-in-cancel",
  copyPreview: "omnigent:mac-chrome:copy-sign-ins-preview",
  copy: "omnigent:mac-chrome:copy-sign-ins",
  reset: "omnigent:mac-chrome:reset",
});
// Panes per Chrome; each holds a page session and a screencast.
const MAX_VIEWERS_PER_CHROME = 16;
const SESSION_ID_RE = /^[A-Za-z0-9._:-]{1,128}$/;

function sessionIdOf(args) {
  const sessionId = args?.sessionId;
  if (typeof sessionId !== "string" || !SESSION_ID_RE.test(sessionId)) {
    throw new Error("A valid sessionId is required");
  }
  return sessionId;
}

function errorResult(error) {
  return { status: "error", error: error?.message ?? String(error) };
}

function registerMacChromeViewerIpc(host, { ipcMain, MessageChannelMain, log = () => {} }) {
  const ownerFor = (event) => host.ownerFor(event);
  const viewersByOwner = new WeakMap();
  const signInByOwner = new WeakMap();

  const viewersOf = (owner) => {
    let viewers = viewersByOwner.get(owner);
    if (!viewers) {
      viewers = new Set();
      viewersByOwner.set(owner, viewers);
    }
    return viewers;
  };
  const signInOf = (owner) => {
    let signIn = signInByOwner.get(owner);
    if (!signIn) {
      signIn = new MacChromeSignInWindow({ owner, log });
      signInByOwner.set(owner, signIn);
    }
    return signIn;
  };
  // Panes reattach on their own; `code` says how (4409 waits for setup to end).
  const closeViewers = (owner, code, reason) => {
    for (const viewer of [...viewersOf(owner)]) viewer.close(code, reason);
  };

  async function attach(event, sessionId) {
    const owner = ownerFor(event);
    if (signInOf(owner).running) return { status: "setting_up" };
    const viewers = viewersOf(owner);
    if (viewers.size >= MAX_VIEWERS_PER_CHROME) {
      return { status: "error", error: "Too many Chrome browser tabs are open." };
    }
    const { connection, tabs } = await host.tabsFor(owner, host.serverOf(event));
    const { port1, port2 } = new MessageChannelMain();
    const release = owner.hold();
    let viewer;
    try {
      viewer = await attachMacChromeViewer({
        connection,
        tabs,
        sessionId,
        port: port1,
        log,
      });
    } catch (error) {
      release();
      throw error;
    }
    viewers.add(viewer);
    viewer.once("closed", () => {
      viewers.delete(viewer);
      release();
    });
    const attachId = randomUUID();
    // contextBridge can't carry ports, so the preload re-posts it to the page by this id.
    event.sender.postMessage(VIEWER_PORT_MESSAGE, { attachId }, [port2]);
    return { status: "ok", attachId };
  }

  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.attach, async (event, args) => {
    try {
      return await attach(event, sessionIdOf(args));
    } catch (error) {
      // The owner refuses viewers while its sign-in window is up, whoever opened it.
      if (error?.reason === "signing_in") return { status: "setting_up" };
      return errorResult(error);
    }
  });

  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.signInStatus, (event) => {
    try {
      return signInOf(ownerFor(event)).status();
    } catch (error) {
      return errorResult(error);
    }
  });

  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.signInStart, async (event, args) => {
    try {
      const owner = ownerFor(event);
      return await signInOf(owner).start(args?.startUrl, {
        beforeStop: () => closeViewers(owner, VIEWER_CLOSE.settingUp, "Signing in"),
      });
    } catch (error) {
      return errorResult(error);
    }
  });

  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.signInCancel, async (event) => {
    try {
      return await signInOf(ownerFor(event)).cancel();
    } catch (error) {
      return errorResult(error);
    }
  });

  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.copyPreview, async (event, args) => {
    try {
      // Only a server window may ask, as for every other channel here.
      ownerFor(event);
      return await previewCopySignInsToMacChrome({ domains: args?.domains ?? [] });
    } catch (error) {
      return errorResult(error);
    }
  });

  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.copy, async (event, args) => {
    try {
      const owner = ownerFor(event);
      owner.touch();
      return await copySignInsToMacChrome({
        domains: args?.domains,
        connect: () => owner.ensure(),
        log,
      });
    } catch (error) {
      return errorResult(error);
    }
  });

  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.reset, async (event) => {
    try {
      const owner = ownerFor(event);
      await signInOf(owner).cancel();
      closeViewers(owner, VIEWER_CLOSE.failed, "The browser was reset");
      return await resetMacChromeProfile(owner);
    } catch (error) {
      return errorResult(error);
    }
  });

  return {
    closeViewers,
    channels: MAC_CHROME_VIEWER_CHANNELS,
  };
}

module.exports = {
  MAC_CHROME_VIEWER_CHANNELS,
  MAX_VIEWERS_PER_CHROME,
  VIEWER_PORT_MESSAGE,
  registerMacChromeViewerIpc,
};
