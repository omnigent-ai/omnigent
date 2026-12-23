"use strict";

// IPC for the Chrome browser tab's Mac Chrome: a local viewer port per pane, and
// the tab's ⋯ menu (sign-in window, Copy from my Chrome, Reset browser) run on
// the desktop instead of a host. Built on the shared Mac Chrome host
// (`macChromeHost.js`), which checks the sender, picks the server's Chrome and
// keeps its per-session tabs.

const { randomUUID } = require("node:crypto");
const { sessionIdOf, userIdOf } = require("./macChromeAgentIpc");
const { VIEWER_CLOSE, attachMacChromeViewer } = require("./macChromeViewer");
const {
  MacChromeSignInWindow,
  copySignInsToMacChrome,
  previewCopySignInsToMacChrome,
  resetMacChromeProfile,
} = require("./macChromeSignIns");
const { createOktaVerifyOpener } = require("./oktaVerify");

const VIEWER_PORT_MESSAGE = "omnigent:mac-chrome-viewer-port";
const MAC_CHROME_VIEWER_CHANNELS = Object.freeze({
  attach: "omnigent:mac-chrome:viewer-attach",
  signInStatus: "omnigent:mac-chrome:sign-in-status",
  signInStart: "omnigent:mac-chrome:sign-in-start",
  signInCancel: "omnigent:mac-chrome:sign-in-cancel",
  copyPreview: "omnigent:mac-chrome:copy-sign-ins-preview",
  copy: "omnigent:mac-chrome:copy-sign-ins",
  reset: "omnigent:mac-chrome:reset",
  openOktaVerify: "omnigent:mac-chrome:open-okta-verify",
});
// Panes per Chrome; each holds a page session and a screencast.
const MAX_VIEWERS_PER_CHROME = 16;
const DIALOG_SITES = 8;

/** The sites with cookies, most first, as "a.example (3), b.example (1) and 4 more sites". */
function siteSummary(sites) {
  const named = sites.slice(0, DIALOG_SITES).map(({ domain, count }) => `${domain} (${count})`);
  const more = sites.length - named.length;
  if (more === 0) return named.join(", ");
  return `${named.join(", ")} and ${more} more ${more === 1 ? "site" : "sites"}`;
}

/**
 * Ask the user, from main, before Chrome's key is touched, as the desktop's own cookie import
 * does (browserIpc.js): the pane's dialog isn't proof a human asked. It names main's own count
 * of the sites that have cookies, never the renderer's list.
 */
async function askToCopySignIns(
  dialog,
  parentWindow,
  { sites, requested, profileName, cookieCount },
) {
  if (!dialog || typeof dialog.showMessageBox !== "function") return false;
  const options =
    cookieCount === 0
      ? {
          type: "info",
          buttons: ["OK"],
          defaultId: 0,
          cancelId: 0,
          noLink: true,
          message: "Your Chrome has no sign-ins for these sites",
          detail:
            requested === null
              ? `The Google Chrome profile "${profileName}" has no sign-ins to import, so nothing was copied.`
              : `The Google Chrome profile "${profileName}" has no cookies for the ${requested} ${requested === 1 ? "site" : "sites"} asked for, so nothing was copied.`,
        }
      : {
          type: "warning",
          buttons: ["Cancel", "Copy"],
          defaultId: 0,
          cancelId: 0,
          noLink: true,
          message: `Copy ${cookieCount} sign-in cookies from your Chrome to Omnigent's Chrome?`,
          detail:
            `From the Google Chrome profile "${profileName}", for ${siteSummary(sites)}. ` +
            "Sessions you let use this Mac's Chrome can then use these sites as you. " +
            "macOS may ask whether Omnigent may use Chrome's key in your Keychain.",
        };
  const parent = parentWindow && !parentWindow.isDestroyed?.() ? parentWindow : null;
  const { response } = parent
    ? await dialog.showMessageBox(parent, options)
    : await dialog.showMessageBox(options);
  // With nothing to copy the only answer is OK, which copies nothing either way.
  return cookieCount > 0 && response === 1;
}

function errorResult(error) {
  return { status: "error", error: error?.message ?? String(error) };
}

function registerMacChromeViewerIpc(
  host,
  {
    ipcMain,
    MessageChannelMain,
    dialog,
    BrowserWindow,
    log = () => {},
    maxViewersPerChrome = MAX_VIEWERS_PER_CHROME,
    // Injected so tests never read this Mac's own Chrome profile or Keychain.
    copySignIns = copySignInsToMacChrome,
    confirmCopy = (event, request) =>
      askToCopySignIns(dialog, BrowserWindow?.fromWebContents?.(event.sender), request),
    // Electron's shell.openExternal; Okta Verify links only, each checked again (oktaVerify.js).
    openExternal = null,
  },
) {
  // One for the viewers and the pane's own handoff, so a page can't open the app twice as often.
  const openOktaVerify = openExternal ? createOktaVerifyOpener({ openExternal }) : null;
  // Attaches under way, by Chrome: each holds its slot under the cap while it reaches Chrome.
  const attachingByOwner = new WeakMap();
  // Each signed-in account of a server has its own Mac Chrome profile.
  const ownerFor = (event, args) => host.ownerFor(event, userIdOf(args));
  const viewersByOwner = new WeakMap();
  // Copies and resets of one Chrome run one at a time, so a copy never lands in a reset profile.
  const profileWorkByOwner = new WeakMap();
  const profileWork = (owner, task) => {
    const next = (profileWorkByOwner.get(owner) ?? Promise.resolve()).then(task, task);
    profileWorkByOwner.set(
      owner,
      next.catch(() => {}),
    );
    return next;
  };
  const signInByOwner = new WeakMap();
  // Every open viewer, with the server and session it shows, for notices about their tabs.
  const openViewers = new Map();
  host.events?.on?.("agent-tab-blocked", ({ server, sessionId, url } = {}) => {
    let site = "A page";
    try {
      site = new URL(url).host || site;
    } catch {
      /* no address to name */
    }
    for (const [viewer, shows] of openViewers) {
      if (shows.server === server && shows.sessionId === sessionId) {
        viewer.notice(
          `${site} didn't load: in a tab the agent has used, pages on private network addresses are blocked.`,
        );
      }
    }
  });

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

  // Neither viewers nor agents may reach the sign-in window, however they got there.
  const signingIn = (owner) => Boolean(signInOf(owner).running) || owner.signingIn === true;

  // A window that navigates, crashes or closes drops its viewers, as their port can't reach it.
  const closeWithSender = (sender, viewer) => {
    const closeViewer = () => viewer.close();
    const onNavigation = (details) => {
      if (details?.isMainFrame !== false && !details?.isSameDocument) closeViewer();
    };
    sender.once?.("destroyed", closeViewer);
    sender.once?.("render-process-gone", closeViewer);
    sender.on?.("did-start-navigation", onNavigation);
    viewer.once("closed", () => {
      sender.removeListener?.("destroyed", closeViewer);
      sender.removeListener?.("render-process-gone", closeViewer);
      sender.removeListener?.("did-start-navigation", onNavigation);
    });
  };

  async function attach(event, args) {
    const sessionId = sessionIdOf(args);
    const viewport = args?.viewport;
    const owner = ownerFor(event, args);
    if (signingIn(owner)) return { status: "setting_up" };
    const viewers = viewersOf(owner);
    const attaching = attachingByOwner.get(owner) ?? 0;
    if (viewers.size + attaching >= maxViewersPerChrome) {
      return { status: "error", error: "Too many Chrome browser tabs are open." };
    }
    attachingByOwner.set(owner, attaching + 1);
    try {
      return await attachHeld(event, owner, viewers, sessionId, viewport);
    } finally {
      attachingByOwner.set(owner, (attachingByOwner.get(owner) ?? 1) - 1);
    }
  }

  async function attachHeld(event, owner, viewers, sessionId, viewport) {
    const { connection, tabs } = await host.tabsFor(owner, host.serverOf(event));
    // A sign-in that started while Chrome was being reached must not be streamed.
    if (signingIn(owner)) return { status: "setting_up" };
    const { port1, port2 } = new MessageChannelMain();
    const release = owner.hold();
    let viewer;
    try {
      viewer = await attachMacChromeViewer({
        connection,
        tabs,
        sessionId,
        port: port1,
        viewport,
        log,
        openOktaVerify,
      });
    } catch (error) {
      release();
      throw error;
    }
    viewer.once("closed", () => {
      viewers.delete(viewer);
      openViewers.delete(viewer);
      release();
    });
    if (signingIn(owner)) {
      viewer.close(VIEWER_CLOSE.settingUp, "Signing in");
      return { status: "setting_up" };
    }
    viewers.add(viewer);
    openViewers.set(viewer, { server: host.serverOf(event), sessionId });
    closeWithSender(event.sender, viewer);
    const attachId = randomUUID();
    try {
      // contextBridge can't carry ports, so the preload re-posts it to the page by this id.
      event.sender.postMessage(VIEWER_PORT_MESSAGE, { attachId }, [port2]);
    } catch (error) {
      viewer.close();
      throw error;
    }
    return { status: "ok", attachId };
  }

  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.attach, async (event, args) => {
    try {
      return await attach(event, args);
    } catch (error) {
      // The owner refuses viewers while its sign-in window is up, whoever opened it.
      if (error?.reason === "signing_in") return { status: "setting_up" };
      return errorResult(error);
    }
  });

  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.signInStatus, (event, args) => {
    try {
      return signInOf(ownerFor(event, args)).status();
    } catch (error) {
      return errorResult(error);
    }
  });

  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.signInStart, async (event, args) => {
    try {
      const owner = ownerFor(event, args);
      return await signInOf(owner).start(args?.startUrl, {
        beforeStop: () => closeViewers(owner, VIEWER_CLOSE.settingUp, "Signing in"),
      });
    } catch (error) {
      return errorResult(error);
    }
  });

  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.signInCancel, async (event, args) => {
    try {
      return await signInOf(ownerFor(event, args)).cancel();
    } catch (error) {
      return errorResult(error);
    }
  });

  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.copyPreview, async (event, args) => {
    try {
      // Only a server window may ask, as for every other channel here.
      ownerFor(event, args);
      return await previewCopySignInsToMacChrome({ domains: args?.domains ?? [] });
    } catch (error) {
      return errorResult(error);
    }
  });

  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.copy, async (event, args) => {
    try {
      const owner = ownerFor(event, args);
      owner.touch();
      return await profileWork(owner, () =>
        copySignIns({
          domains: args?.domains,
          // Every site in the user's Chrome; main's own confirm names what that holds.
          all: args?.all === true,
          // Through the host, so its browser-level hold is on before the copy uses Chrome.
          connect: async () => (await host.tabsFor(owner, host.serverOf(event))).connection,
          confirm: (request) => confirmCopy(event, request),
          log,
        }),
      );
    } catch (error) {
      return errorResult(error);
    }
  });

  // The host's Chrome hands its Okta Verify link to the pane, which asks here when the
  // session's host is this Mac.
  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.openOktaVerify, async (event, args) => {
    try {
      // Only a server window may ask, as for every other channel here.
      ownerFor(event, args);
      if (!openOktaVerify) return { status: "not_supported" };
      return { status: await openOktaVerify(args?.url) };
    } catch (error) {
      return errorResult(error);
    }
  });

  ipcMain.handle(MAC_CHROME_VIEWER_CHANNELS.reset, async (event, args) => {
    try {
      const owner = ownerFor(event, args);
      return await profileWork(owner, async () => {
        const signIn = signInOf(owner);
        await signIn.cancel();
        closeViewers(owner, VIEWER_CLOSE.failed, "The browser was reset");
        const result = await resetMacChromeProfile(owner);
        if (result.status === "ok") signIn.forgetCompletion();
        return result;
      });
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
  askToCopySignIns,
  MAX_VIEWERS_PER_CHROME,
  VIEWER_PORT_MESSAGE,
  registerMacChromeViewerIpc,
};
