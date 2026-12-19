"use strict";

// The agent's browser actions on a session's Mac Chrome tabs. The existing
// agent modules (agentBrowserActions.js, browserInput.js) take an Electron
// webContents; MacChromePageContents is the part of one they use, built over a
// persistent CDP page session (macChromeCdp.js). Every tab the agent acts in is
// held to the agent navigation policy by a MacChromeWatch.

const { EventEmitter } = require("node:events");
const { HISTORY_ACTIONS, performAgentBrowserAction } = require("./agentBrowserActions");
const { beforeAgentDeadline } = require("./agentDeadline");
const { buildBrowserActionScript } = require("./browserActionScript.mjs");
const { isAgentNavigationAllowed } = require("./browserUrlPolicy");
const { MacChromeWatch, guardBrowserWorker } = require("./macChromeWatch");
const { StepRefusal } = require("./macChromeStep");
const { withTimeout } = require("./withTimeout");

const LOAD_POLL_MS = 50;
// After an input or history step, a navigation it started has this long to begin.
const NAVIGATION_START_MS = 150;
const SCREENSHOT_QUALITY = 80;
const SCREENSHOT_MAX_SIDE = 1568;
// A service worker stops in milliseconds; one that doesn't by then stays withheld.
const WORKER_STOP_TIMEOUT_MS = 3000;
// Chrome's first list of service worker versions comes in milliseconds after ServiceWorker.enable.
const WORKER_SNAPSHOT_WAIT_MS = 1000;
// A page whose script is stuck (an open alert) answers nothing; it is brought to the front.
const VISIBILITY_TIMEOUT_MS = 300;
// The dialogs a result tells of; any more are only counted.
const MAX_DIALOG_NOTICES = 3;
const TAB_GONE_ERROR = "the tab closed before the page loaded; Chrome may have stopped";
// Workers Chrome holds at browser level until guarded: one can outlive the tab that started it.
const WORKER_TYPES = new Set(["service_worker", "shared_worker"]);

const sleep = (ms) =>
  new Promise((resolve) => {
    setTimeout(resolve, ms);
  });

/** The webContents surface the agent modules use, over one CDP page session. */
class MacChromePageContents extends EventEmitter {
  constructor(page) {
    super();
    this.debugger = page;
    this.page = page;
    this.url = "about:blank";
    this.title = "";
    this.loading = false;
    this.mainFrameId = null;
    this.loaderId = null;
    this.destroyed = false;
    page.on("message", (_event, method, params, sessionId) => {
      if (!sessionId || sessionId === page.sessionId) this.onEvent(method, params);
    });
    page.on("detach", () => {
      this.destroyed = true;
    });
  }

  async init() {
    await this.page.sendCommand("Page.enable");
    await this.page.sendCommand("Runtime.enable");
    const { frameTree } = await this.page.sendCommand("Page.getFrameTree");
    this.mainFrameId = frameTree?.frame?.id ?? null;
    this.loaderId = frameTree?.frame?.loaderId ?? null;
    this.url = frameTree?.frame?.url ?? this.url;
    // Not awaited: a pop-up held paused for its guard runs no script until it resumes.
    void this.refreshTitle();
  }

  onEvent(method, params) {
    const frameId = params?.frameId ?? params?.frame?.id;
    const main = frameId !== undefined && frameId === this.mainFrameId;
    if (method === "Page.frameStartedLoading" && main) {
      this.loading = true;
      this.emit("did-start-navigation", { isMainFrame: true, isSameDocument: false });
    } else if (method === "Page.frameStoppedLoading" && main) {
      this.loading = false;
      void this.refreshTitle();
    } else if (method === "Page.frameNavigated" && !params.frame.parentId) {
      this.mainFrameId = params.frame.id;
      this.loaderId = params.frame.loaderId;
      this.url = params.frame.url + (params.frame.urlFragment ?? "");
      this.emit("did-navigate", {}, this.url);
    } else if (method === "Page.navigatedWithinDocument" && main) {
      this.url = params.url;
    }
  }

  async refreshTitle() {
    try {
      this.title = String((await this.executeJavaScript("document.title")) ?? "");
    } catch {
      /* between documents */
    }
  }

  getURL() {
    return this.url;
  }

  getTitle() {
    return this.title;
  }

  isLoading() {
    return this.loading;
  }

  isLoadingMainFrame() {
    return this.loading;
  }

  isDestroyed() {
    return this.destroyed;
  }

  async executeJavaScript(js, userGesture = false) {
    const answer = await this.page.sendCommand("Runtime.evaluate", {
      expression: js,
      awaitPromise: true,
      returnByValue: true,
      userGesture,
    });
    if (answer.exceptionDetails) {
      const description =
        answer.exceptionDetails.exception?.description ??
        answer.exceptionDetails.text ??
        "script failed";
      throw new Error(
        String(description)
          .split("\n")[0]
          .replace(/^[A-Za-z]*Error: /, ""),
      );
    }
    return answer.result?.value;
  }

  /** Wait for the document `loaderId` to commit and stop loading, up to `deadlineAt`. */
  async loaded(loaderId, deadlineAt) {
    while (Date.now() < deadlineAt && !this.destroyed) {
      if (this.loaderId === loaderId && !this.loading) return true;
      // oxlint-disable-next-line no-await-in-loop -- polls until the load ends
      await sleep(LOAD_POLL_MS);
    }
    return false;
  }

  /** Wait for the main frame to stop loading, up to `deadlineAt`. */
  async settled(deadlineAt, { atLeastMs = 0 } = {}) {
    const startedAt = Date.now();
    while (Date.now() < deadlineAt && !this.destroyed) {
      if (!this.loading && Date.now() - startedAt >= atLeastMs) return true;
      // oxlint-disable-next-line no-await-in-loop -- polls until the load ends
      await sleep(LOAD_POLL_MS);
    }
    return !this.loading;
  }
}

/** Why an action that ran out of time stopped; nothing after the check was done. */
const EXPIRED_ERROR = "the browser action ran out of time before it could start; nothing was done";
const LATE_ERROR = "the browser action ran out of time; it stopped before going on";

class ExpiredError extends Error {}

/** Throw once the action's time is up, before its next side effect. */
function live(deadlineAt, message = LATE_ERROR) {
  if (Date.now() >= deadlineAt) throw new ExpiredError(message);
}

// Agents open web pages only: a data: or blob: document is a code channel the policy refuses.
// Localhost only where the session's host may use it, as in the in-app browser.
function agentNavigationRefusal(url, allowLocalhost) {
  if (url === "about:blank") return null;
  const verdict = isAgentNavigationAllowed(url, { allowLocalhost });
  return verdict.ok ? null : verdict;
}

/** A navigation refused by the policy, keeping `localhostBlocked` for the localhost recovery. */
function refusedNavigation(verdict) {
  return {
    ok: false,
    error: verdict.error,
    ...(verdict.localhostBlocked ? { localhostBlocked: true } : {}),
  };
}

// Where the session's host may open localhost, for one action; none by default.
const NO_LOCALHOST = Object.freeze({
  allowsLocalhost: () => false,
  sourceHostId: null,
  hostLocal: false,
});
const HOST_CHANGED_ERROR = "Session host changed; the previous browser page is no longer available";
const REVOKED_ERROR = "The previous browser page is no longer available";
const CLEAR_FAILED_ERROR = "Unable to clear the previous browser page";
// Long enough for about:blank to commit; a tab that can't is left refusing.
const CLEAR_TIMEOUT_MS = 5000;

class ActionRefusal extends Error {}

/** One agent tab: its page contents, watch and the registry methods agentBrowserActions.js calls. */
async function guardAgentPage(
  page,
  { resolveHost, resolveProxy, onBlocked, log, paused = false, policy = NO_LOCALHOST },
) {
  const targetId = page.targetId;
  const contents = new MacChromePageContents(page);
  const watch = new MacChromeWatch(page, { resolveHost, resolveProxy, onBlocked, log });
  watch.setAllowLocalhost(policy.allowsLocalhost);
  // An open dialog stops the page's script, so every action would wait out its time: each is
  // dismissed (a "leave this page?" accepted). The agent hears of a few, with the document that
  // showed each: what one said is page data (see withDialogs).
  const dialogs = { shown: [], omitted: 0 };
  // Downloads Chrome refused for this tab since its last result (createMacChromeAgent).
  const downloads = { blocked: 0 };
  page.on("message", (_event, method, params, sessionId) => {
    if (method !== "Page.javascriptDialogOpening" || sessionId) return;
    void page
      .sendCommand("Page.handleJavaScriptDialog", { accept: params.type === "beforeunload" })
      .catch(() => {});
    if (dialogs.shown.length >= MAX_DIALOG_NOTICES) {
      dialogs.omitted += 1;
      return;
    }
    dialogs.shown.push({
      type: String(params.type ?? "dialog"),
      message: String(params.message ?? "").slice(0, 200),
      loaderId: watch.currentLoaderId,
    });
  });
  try {
    // A paused pop-up runs once its requests are held; the rest waits for it to run.
    await watch.start({ paused });
    await contents.init();
  } catch (error) {
    await page.detach().catch(() => {});
    throw error;
  }
  const registry = {
    checkAgentNavigation: (_conversationId, url) => watch.verdictFor(url),
    async agentNavigateHistory(_conversationId, action, { deadlineAt }) {
      let destination = contents.getURL();
      let entryId = null;
      if (action !== "reload") {
        const history = await page.sendCommand("Page.getNavigationHistory");
        const entry = history.entries?.[history.currentIndex + (action === "go_back" ? -1 : 1)];
        if (!entry) {
          return { ok: false, error: `there's no page to ${action.replace("_", " ")} to` };
        }
        destination = entry.url;
        entryId = entry.id;
      }
      // A navigation like any other: the page it loads is held to the policy before it's asked for.
      const refusal = agentNavigationRefusal(destination, watch.localhostAllowed());
      if (refusal) return refusedNavigation(refusal);
      if (destination !== "about:blank") {
        const verdict = await watch.verdictFor(destination);
        if (!verdict.ok) return refusedNavigation(verdict);
      }
      live(deadlineAt);
      if (entryId === null) await page.sendCommand("Page.reload");
      else await page.sendCommand("Page.navigateToHistoryEntry", { entryId });
      await contents.settled(deadlineAt, { atLeastMs: NAVIGATION_START_MS });
      // Page data: the agent gets it only once the document it loaded may be read (pageResult).
      return { ok: true, url: contents.getURL(), title: contents.getTitle() };
    },
  };
  return {
    targetId,
    page,
    contents,
    watch,
    registry,
    dialogs,
    downloads,
    policy,
    entry: { view: { webContents: contents } },
  };
}

/**
 * The agent's operations for one Mac Chrome connection, in each session's own
 * tabs (macChromeTabs.js), shaped like the desktop bridge's results so the
 * renderer's relay reads them unchanged.
 */
function createMacChromeAgent(
  connection,
  tabs,
  { resolveHost, resolveProxy, onBlocked, log = () => {} } = {},
) {
  const open = new Map();
  const guardOptions = { resolveHost, resolveProxy, onBlocked, log };
  tabs.on("reset", () => open.clear());

  // The agent's tabs, once guarded.
  const guarded = new Set();

  function remember(targetId, pending) {
    open.set(targetId, pending);
    pending.then(
      (tab) => {
        guarded.add(tab);
        tab.page.once("detach", () => {
          open.delete(targetId);
          guarded.delete(tab);
        });
      },
      () => open.delete(targetId),
    );
    return pending;
  }

  /**
   * Whether a browser-level worker of `workerUrl`'s origin may open localhost now: its clients
   * are that origin's pages, so only if some agent tab shows that origin and every one that
   * does may. With none it may not, as a worker in a partition with no agent view in-app.
   */
  function workerMayUseLocalhost(workerUrl) {
    const origin = originOf(workerUrl);
    const clients = [...guarded].filter((tab) => originOf(tab.contents.getURL()) === origin);
    return clients.length > 0 && clients.every((tab) => tab.watch.localhostAllowed());
  }

  /** Follow the session's localhost rule from this action on, asked live; none while revoked. */
  function applyPolicy(tab, policy) {
    tab.policy = policy;
    tab.watch.setAllowLocalhost(() => !tab.revoked && policy.allowsLocalhost() === true);
  }

  // A tab, or one of its frames or workers, the agent acts in: what it opens is the agent's too.
  async function agentOpener(targetId) {
    if (!targetId) return null;
    const tabsNow = await Promise.allSettled([...open.values()]);
    for (const settled of tabsNow) {
      const tab = settled.status === "fulfilled" ? settled.value : null;
      if (tab && (tab.targetId === targetId || tab.watch.hasChildTarget(targetId))) return tab;
    }
    return null;
  }

  // Every new page starts paused (browser-level auto-attach): a pop-up an agent tab opened is
  // guarded before its first request, so a click can't send it to the Mac's localhost.
  async function onPageAttached({ sessionId, targetInfo, waitingForDebugger }) {
    // A page's service or shared worker runs on after the tab leaves its scope or closes, so
    // it is held here too, not only under the tab: a new one paused, and one already running
    // when the agent started too. An extension's is no page's.
    if (WORKER_TYPES.has(targetInfo?.type) && !/^chrome-extension:/i.test(targetInfo.url ?? "")) {
      await guardBrowserWorker(
        connection,
        { sessionId, targetInfo, waitingForDebugger },
        {
          resolveHost,
          resolveProxy,
          allowLocalhost: () => workerMayUseLocalhost(targetInfo.url),
          log,
          onRefused: (error) =>
            refuseWorker(sessionId, targetInfo, error, { running: !waitingForDebugger }),
        },
      );
      return;
    }
    // Otherwise only a new target is held paused. Chrome also announces every session
    // attachToTarget makes (the agent's, the viewer's) here, and those must be left alone.
    if (!waitingForDebugger) return;
    const opener = targetInfo?.type === "page" ? await agentOpener(targetInfo.openerId) : null;
    if (!opener) {
      await connection.send("Runtime.runIfWaitingForDebugger", {}, { sessionId }).catch(() => {});
      await connection.send("Target.detachFromTarget", { sessionId }).catch(() => {});
      return;
    }
    let page;
    try {
      page = connection.adoptSession(sessionId, targetInfo.targetId);
      // A pop-up follows its opener's localhost rule.
      await remember(
        targetInfo.targetId,
        guardAgentPage(page, { ...guardOptions, paused: true, policy: opener.policy }),
      );
    } catch (error) {
      // Fail closed: a pop-up that couldn't be held never runs.
      log(`Mac Chrome closed an agent pop-up it couldn't guard: ${error.message}`);
      await connection
        .send("Target.closeTarget", { targetId: targetInfo.targetId })
        .catch(() => {});
    }
  }

  // Workers refused (one running before the agent's hold, or one that got something the agent
  // may not see), by session: until it has stopped, its origin's documents are withheld from
  // the agent, as are those it may already have fed. And the ends under way, which the
  // agent's first action waits for.
  const refusedWorkers = new Map();
  const ending = new Set();

  function originOf(url) {
    try {
      return new URL(url).origin;
    } catch {
      return null;
    }
  }

  function refuseWorker(sessionId, targetInfo, error, { running = false } = {}) {
    const origin = originOf(targetInfo.url);
    if (!origin) return;
    const serviceWorker = targetInfo.type === "service_worker";
    // A shared worker's refusal ends with its session; a held service worker's once it has
    // stopped. One that was running before the hold stays refused for this Chrome's run:
    // Chrome never holds that version's requests, restarted or not (checked on real Chrome).
    const forThisRun = serviceWorker && running;
    refusedWorkers.set(sessionId, { origin, error, untilStopped: serviceWorker });
    void Promise.allSettled([...open.values()]).then((tabsNow) => {
      for (const settled of tabsNow) {
        const tab = settled.status === "fulfilled" ? settled.value : null;
        if (tab && originOf(tab.contents.getURL()) === origin) tab.watch.taint(null, error);
      }
    });
    const end = serviceWorker
      ? stopServiceWorker(sessionId, targetInfo.url).then((stopped) => {
          if (stopped && !forThisRun) refusedWorkers.delete(sessionId);
          else if (!stopped)
            log(`Mac Chrome couldn't stop a service worker; ${origin} stays withheld`);
        })
      : connection.send("Target.closeTarget", { targetId: targetInfo.targetId }).catch(() => {});
    ending.add(end);
    void end.finally(() => ending.delete(end));
  }

  /**
   * Stop a service worker's running versions; whether they stopped. Closing its target
   * doesn't, and while a session is attached Chrome keeps it running and restarts it on that
   * session unheld, so ours goes first. Its next start is paused and held.
   */
  async function stopServiceWorker(sessionId, scriptUrl) {
    await connection.send("Target.detachFromTarget", { sessionId }).catch(() => {});
    // Only a page's session has Chrome's ServiceWorker domain.
    const { targetInfos = [] } = await connection.send("Target.getTargets").catch(() => ({}));
    const host = targetInfos.find((info) => info.type === "page");
    if (!host) return false;
    let page;
    try {
      page = await connection.attachToTarget(host.targetId);
    } catch {
      return false;
    }
    try {
      const running = new Set();
      // Whether Chrome's snapshot named this worker's script: until then, nothing is known stopped.
      let seen = false;
      let settle;
      const stopped = new Promise((resolve) => {
        settle = resolve;
      });
      let snapshotArrived;
      const snapshot = new Promise((resolve) => {
        snapshotArrived = resolve;
      });
      page.on("message", (_event, method, params) => {
        if (method !== "ServiceWorker.workerVersionUpdated") return;
        snapshotArrived();
        for (const version of params.versions ?? []) {
          if (version.scriptURL !== scriptUrl) continue;
          seen = true;
          if (version.runningStatus === "stopped") {
            running.delete(version.versionId);
          } else if (!running.has(version.versionId)) {
            running.add(version.versionId);
            void page.sendCommand("ServiceWorker.stopWorker", { versionId: version.versionId });
          }
        }
        if (seen && running.size === 0) settle(true);
      });
      await page.sendCommand("ServiceWorker.enable");
      // Chrome lists the versions after its reply, so an empty list right now means nothing.
      await withTimeout(snapshot, WORKER_SNAPSHOT_WAIT_MS, "").catch(() => {});
      if (!seen) {
        // Not named (or no snapshot in time): stop every worker rather than assume this one did.
        await page.sendCommand("ServiceWorker.stopAllWorkers");
        return true;
      }
      return await withTimeout(stopped, WORKER_STOP_TIMEOUT_MS, "").catch(() => false);
    } catch {
      return false;
    } finally {
      await page.detach().catch(() => {});
    }
  }

  /**
   * Why the agent, under this action's `policy`, may not see one of the tab's documents (the
   * current one by default), or null when it may: a cleared or previous host's page, a
   * refused worker's origin, or one the watch withholds.
   */
  function readRefusal(tab, policy, loaderId = tab.watch.currentLoaderId) {
    if (tab.revoked) return REVOKED_ERROR;
    if (hostChangedFor(tab, policy)) return HOST_CHANGED_ERROR;
    const origin = originOf(tab.watch.documentUrl(loaderId) ?? tab.contents.getURL());
    for (const worker of refusedWorkers.values()) {
      if (worker.origin === origin) return worker.error;
    }
    return tab.watch.documentError(loaderId);
  }

  /**
   * The one way a result carrying anything a page produced (its URL, title, pixels, a script's
   * output or error, a dialog's text) reaches the agent: only while the document it came from
   * and the tab's document now may be read. Otherwise the agent gets the refusal, and nothing
   * of the page. `navigation`: the result is the document the action loads, so the page the
   * tab showed before needn't be readable.
   */
  async function pageResult(tab, policy, read, { navigation = false } = {}) {
    const from = tab.watch.currentLoaderId;
    if (!navigation) {
      const refused = readRefusal(tab, policy);
      if (refused) return withDialogs(tab, policy, { ok: false, error: refused });
    }
    const refusalNow = () =>
      readRefusal(tab, policy) ??
      (navigation || from === tab.watch.currentLoaderId ? null : readRefusal(tab, policy, from));
    let result;
    try {
      result = await read();
    } catch (error) {
      // A page's script can raise its own text; ours (out of time, refused) carry none.
      if (
        error instanceof ExpiredError ||
        error instanceof ActionRefusal ||
        error instanceof StepRefusal
      ) {
        throw error;
      }
      const refused = refusalNow();
      if (refused) return withDialogs(tab, policy, { ok: false, error: refused });
      throw error;
    }
    const refused = refusalNow();
    return withDialogs(tab, policy, refused ? { ok: false, error: refused } : result);
  }

  connection.on("event", (method, params, sessionId) => {
    if (sessionId) return;
    if (method === "Browser.downloadWillBegin") noteBlockedDownload(params.frameId);
    else if (method === "Target.attachedToTarget") void onPageAttached(params);
    else if (
      method === "Target.detachedFromTarget" &&
      !refusedWorkers.get(params.sessionId)?.untilStopped
    ) {
      refusedWorkers.delete(params.sessionId);
    }
  });
  /** A download a page started, which Chrome refused: the agent hears of it in its tab's next result. */
  function noteBlockedDownload(frameId) {
    const tab =
      [...guarded].find((t) => t.targetId === frameId || t.contents.mainFrameId === frameId) ??
      [...guarded].find((t) => t.watch.hasChildTarget(frameId));
    if (tab) tab.downloads.blocked += 1;
  }

  // Pop-ups are held only once this is on, so no tab is used before it, and a failure is retried.
  // Chrome announces the workers already running before it answers; they end first. Downloads
  // are refused: a page the agent opens could otherwise write files to the Mac unasked.
  let autoAttaching = null;
  function ready() {
    autoAttaching ??= Promise.all([
      connection.send("Target.setAutoAttach", {
        autoAttach: true,
        waitForDebuggerOnStart: true,
        flatten: true,
        filter: [
          { type: "page", exclude: false },
          { type: "service_worker", exclude: false },
          { type: "shared_worker", exclude: false },
          { exclude: true },
        ],
      }),
      connection.send("Browser.setDownloadBehavior", { behavior: "deny", eventsEnabled: true }),
    ])
      .then(() => Promise.allSettled([...ending]))
      .catch((error) => {
        autoAttaching = null;
        throw error;
      });
    return autoAttaching;
  }
  ready().catch(() => {});

  async function tabFor(targetId, policy) {
    await ready();
    let pending = open.get(targetId);
    if (!pending) {
      pending = remember(
        targetId,
        connection
          .attachToTarget(targetId)
          .then((page) => guardAgentPage(page, { ...guardOptions, policy })),
      );
    }
    return pending;
  }

  /**
   * Clear a tab's page from the session's previous host, as the in-app browser's
   * revokeAgentView does: refused from the start, and released only once about:blank has
   * loaded; whether it did. Its watch records the blank page as the tab's document then.
   */
  async function clearTab(tab) {
    tab.revoked = true;
    try {
      const answer = await tab.page.sendCommand("Page.navigate", { url: "about:blank" });
      if (answer.errorText) return false;
      const deadlineAt = Date.now() + CLEAR_TIMEOUT_MS;
      const loaded = answer.loaderId
        ? await tab.contents.loaded(answer.loaderId, deadlineAt)
        : await tab.contents.settled(deadlineAt);
      if (!loaded || tab.contents.isDestroyed() || tab.contents.getURL() !== "about:blank") {
        return false;
      }
      tab.revoked = false;
      return true;
    } catch {
      return false;
    }
  }

  /** Whether the tab shows a page from the session's previous host's localhost. */
  function hostChangedFor(tab, policy) {
    return (
      tab.policy.hostLocal && (!policy.hostLocal || policy.sourceHostId !== tab.policy.sourceHostId)
    );
  }

  /** List metadata only for the unchanged page the agent may currently read; others are withheld. */
  async function listedTab(sessionId, { targetId, url: before }, current, policy) {
    const listed = { tab_id: targetId, url: "", title: "", current: targetId === current };
    const withheld = { ...listed, withheld: true };
    try {
      const tab = await tabFor(targetId, policy);
      if (readRefusal(tab, policy)) return withheld;
      const now = tabs.sessionTabs(sessionId).find((t) => t.targetId === targetId);
      if (!now || now.url !== before || tab.contents.getURL() !== before) return withheld;
      return { ...listed, url: now.url, title: now.title };
    } catch {
      return withheld;
    }
  }

  /**
   * The session's tab to act in, under this action's localhost rule. A page from the
   * session's previous host's localhost is cleared, as the in-app browser clears its view:
   * only a navigation may go on from there.
   */
  async function agentTab(sessionId, policy = NO_LOCALHOST, { navigating = false } = {}) {
    const targetId = await tabs.agentTab(sessionId);
    const tab = await tabFor(targetId, policy);
    tabs.markUsed(sessionId, targetId);
    // A tab still showing an uncleared page refuses everything but a navigation, which clears it.
    if (hostChangedFor(tab, policy) || tab.revoked) {
      if (!navigating && tab.revoked) throw new ActionRefusal(REVOKED_ERROR);
      const cleared = await clearTab(tab);
      if (!cleared) throw new ActionRefusal(CLEAR_FAILED_ERROR);
      applyPolicy(tab, policy);
      if (!navigating) throw new ActionRefusal(HOST_CHANGED_ERROR);
    }
    applyPolicy(tab, policy);
    // Headless Chrome throttles a hidden tab: a click there takes seconds, not a fraction of
    // one. Each session's tabs have their own window, so only its own tab (a pop-up) can hide
    // it, and it is brought to the front only then.
    const visibility = await withTimeout(
      tab.contents.executeJavaScript("document.visibilityState"),
      VISIBILITY_TIMEOUT_MS,
      "",
    ).catch(() => null);
    if (visibility !== "visible") {
      await connection.send("Target.activateTarget", { targetId }).catch(() => {});
    }
    return tab;
  }

  async function navigateTab(tab, url, deadlineAt) {
    const refusal = agentNavigationRefusal(url, tab.watch.localhostAllowed());
    if (refusal) return refusedNavigation(refusal);
    const verdict = await tab.watch.verdictFor(url);
    if (!verdict.ok) return refusedNavigation(verdict);
    live(deadlineAt);
    const answer = await tab.page.sendCommand("Page.navigate", { url });
    if (answer.errorText) {
      return { ok: false, error: `navigation failed: ${answer.errorText}` };
    }
    // Events may come before or after the reply: wait for this navigation's own document.
    if (answer.loaderId) await tab.contents.loaded(answer.loaderId, deadlineAt);
    else await tab.contents.settled(deadlineAt);
    // A Chrome that died mid-load didn't navigate; the next action would land in a new tab.
    if (tab.contents.isDestroyed()) return { ok: false, error: TAB_GONE_ERROR };
    return { ok: true };
  }

  async function screenshot(tab, deadlineAt) {
    const metrics = await tab.page.sendCommand("Page.getLayoutMetrics");
    const viewport = metrics.cssVisualViewport ?? metrics.cssLayoutViewport ?? {};
    const width = viewport.clientWidth || 1280;
    const height = viewport.clientHeight || 800;
    const dpr =
      Number(await tab.contents.executeJavaScript("devicePixelRatio").catch(() => 1)) || 1;
    // CSS size, capped at the long side models read best: a 2x Chrome would send four times the bytes.
    const scale = Math.min(1, SCREENSHOT_MAX_SIDE / Math.max(width, height)) / dpr;
    live(deadlineAt);
    const shot = await beforeAgentDeadline(
      tab.page.sendCommand("Page.captureScreenshot", {
        format: "jpeg",
        quality: SCREENSHOT_QUALITY,
        clip: { x: viewport.pageX ?? 0, y: viewport.pageY ?? 0, width, height, scale },
      }),
      deadlineAt,
    );
    return { ok: true, dataUrl: `data:image/jpeg;base64,${shot.data}` };
  }

  // The agent's pick is the session's shown tab too, so the viewer and later actions follow it.
  function choose(sessionId, targetId) {
    tabs.setShownTab(sessionId, targetId);
    tabs.markUsed(sessionId, targetId);
  }

  async function manageTabs(sessionId, args, deadlineAt, policy) {
    const current = await tabs.agentTab(sessionId);
    switch (args?.action ?? "list") {
      case "list":
        return {
          ok: true,
          data: {
            tabs: await Promise.all(
              tabs.sessionTabs(sessionId).map((tab) => listedTab(sessionId, tab, current, policy)),
            ),
            current_tab_id: current,
          },
        };
      case "new": {
        const url = typeof args.url === "string" && args.url ? args.url : null;
        if (url) {
          const refusal = agentNavigationRefusal(url, policy.allowsLocalhost() === true);
          if (refusal) return refusedNavigation(refusal);
          const tab = await agentTab(sessionId, policy, { navigating: true });
          const verdict = await tab.watch.verdictFor(url);
          if (!verdict.ok) return refusedNavigation(verdict);
        }
        live(deadlineAt);
        const targetId = await tabs.openTab(sessionId);
        choose(sessionId, targetId);
        if (url) {
          // The new tab itself, whatever the session showed before.
          const opened = await tabFor(targetId, policy);
          applyPolicy(opened, policy);
          const navigated = await navigateTab(opened, url, deadlineAt);
          if (!navigated.ok) return navigated;
        }
        return { ok: true, data: { tab_id: targetId, ...(url ? { url } : {}) } };
      }
      case "select": {
        const tabId = typeof args.tab_id === "string" ? args.tab_id : null;
        if (!tabId) return { ok: false, error: "tab_id is required to select a tab" };
        if (tabs.ownerOf(tabId) !== sessionId) {
          return { ok: false, error: `there's no tab ${tabId}` };
        }
        live(deadlineAt);
        choose(sessionId, tabId);
        return { ok: true, data: { tab_id: tabId } };
      }
      case "close": {
        const tabId = typeof args.tab_id === "string" ? args.tab_id : current;
        if (tabs.ownerOf(tabId) !== sessionId) {
          return { ok: false, error: `there's no tab ${tabId}` };
        }
        live(deadlineAt);
        await tabs.closeTab(sessionId, tabId);
        return {
          ok: true,
          data: { closed_tab_id: tabId, current_tab_id: await tabs.agentTab(sessionId) },
        };
      }
      default:
        return { ok: false, error: "action must be one of list, new, select, close" };
    }
  }

  // Each operation starts only while the action still has time, and stops at its next step after.
  const timed =
    (fn) =>
    async (...args) => {
      const { deadlineAt } = args.at(-1) ?? {};
      try {
        live(deadlineAt, EXPIRED_ERROR);
        return await fn(...args);
      } catch (error) {
        if (
          error instanceof ExpiredError ||
          error instanceof ActionRefusal ||
          error instanceof StepRefusal
        ) {
          return { ok: false, error: error.message };
        }
        throw error;
      }
    };

  function performInTab(tab, sessionId, action, params, deadlineAt, policy) {
    // A history move loads another document: what it returns is that document's.
    return pageResult(
      tab,
      policy,
      async () => {
        live(deadlineAt);
        const agent = await performAgentBrowserAction(
          tab.registry,
          tab.entry,
          sessionId,
          action,
          params,
          { agentContextFor: () => ({ agentRequested: true }), deadlineAt },
        );
        if (agent) return agent;
        // snapshot and the basic scripts, as browserIpc's fallback.
        const { provenance: _provenance, ...actionParams } = params ?? {};
        const result = await beforeAgentDeadline(
          tab.contents.executeJavaScript(buildBrowserActionScript(action, actionParams), false),
          deadlineAt,
        );
        return { ok: true, result: typeof result === "string" ? result : JSON.stringify(result) };
      },
      { navigation: HISTORY_ACTIONS.has(action) },
    );
  }

  /**
   * The result, telling the agent of the dialogs the desktop dismissed in the tab meanwhile:
   * what each said only while the document that showed it may be read, at most a few.
   */
  function withDialogs(tab, policy, result) {
    const { shown, omitted } = tab.dialogs;
    const notices = [];
    if (shown.length > 0 || omitted > 0) {
      const told = shown
        .splice(0)
        .map(({ type, message, loaderId }) =>
          readRefusal(tab, policy, loaderId) ? `a dialog (${type})` : `${type} "${message}"`,
        );
      tab.dialogs.omitted = 0;
      if (omitted > 0) told.push(`${omitted} more dialog${omitted === 1 ? "" : "s"}`);
      notices.push(`The page showed ${told.join(", ")}; the desktop dismissed it.`);
    }
    // Told by count only: a file's name and address are the page's.
    const { blocked } = tab.downloads;
    if (blocked > 0) {
      tab.downloads.blocked = 0;
      notices.push(
        blocked === 1
          ? "The page tried to download a file; the desktop blocked it."
          : `The page tried to download ${blocked} files; the desktop blocked them.`,
      );
    }
    return notices.length > 0 ? { ...result, notice: notices.join(" ") } : result;
  }

  async function screenshotAction(sessionId, { deadlineAt, policy }) {
    const tab = await agentTab(sessionId, policy);
    return pageResult(tab, policy, () => screenshot(tab, deadlineAt));
  }

  async function performAction(sessionId, action, params, { deadlineAt, policy }) {
    // A history move is a navigation: it may leave a page from the previous host.
    const tab = await agentTab(sessionId, policy, { navigating: HISTORY_ACTIONS.has(action) });
    return performInTab(tab, sessionId, action, params, deadlineAt, policy);
  }

  return {
    navigate: timed(async (sessionId, url, { deadlineAt, policy }) => {
      const tab = await agentTab(sessionId, policy, { navigating: true });
      // A navigation's result is the policy's word or Chrome's, nothing of a page; its dialogs are.
      return withDialogs(tab, policy, await navigateTab(tab, url, deadlineAt));
    }),
    screenshot: timed(screenshotAction),
    perform: timed(performAction),
    tabs: timed((sessionId, args, { deadlineAt, policy = NO_LOCALHOST }) =>
      manageTabs(sessionId, args, deadlineAt, policy),
    ),
  };
}

module.exports = { EXPIRED_ERROR, LATE_ERROR, MacChromePageContents, createMacChromeAgent };
