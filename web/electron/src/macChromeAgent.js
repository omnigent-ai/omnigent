"use strict";

// POC: run the agent's browser actions on a session's Mac Chrome tab. The
// existing agent modules (agentBrowserActions.js, browserInput.js) take an
// Electron webContents; MacChromePageContents is the part of one they use,
// built over a CDP page session from macChromeCdp.js.

const { EventEmitter } = require("node:events");
const { performAgentBrowserAction } = require("./agentBrowserActions");
const { buildBrowserActionScript } = require("./browserActionScript.mjs");
const { checkAgentNavigation } = require("./browserUrlPolicy");

const LOAD_POLL_MS = 50;
const SCREENSHOT_QUALITY = 80;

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
    this.destroyed = false;
    page.on("message", (_event, method, params) => this.onEvent(method, params));
    page.on("detach", () => {
      this.destroyed = true;
    });
  }

  async init() {
    await this.page.sendCommand("Page.enable");
    await this.page.sendCommand("Runtime.enable");
    const { frameTree } = await this.page.sendCommand("Page.getFrameTree");
    this.mainFrameId = frameTree?.frame?.id ?? null;
    this.url = frameTree?.frame?.url ?? this.url;
    await this.refreshTitle();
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

  /** Wait for the main frame to stop loading, up to `deadlineAt`. */
  async settled(deadlineAt, { atLeastMs = 0 } = {}) {
    const startedAt = Date.now();
    while (Date.now() < deadlineAt) {
      if (!this.loading && Date.now() - startedAt >= atLeastMs) return true;
      // oxlint-disable-next-line no-await-in-loop -- polls until the load ends
      await sleep(LOAD_POLL_MS);
    }
    return !this.loading;
  }
}

/** The registry methods agentBrowserActions.js calls, for one Mac Chrome tab. */
function macChromeRegistry(contents) {
  return {
    checkAgentNavigation: (_conversationId, url) => checkAgentNavigation(url, {}),
    async agentNavigateHistory(_conversationId, action, { deadlineAt }) {
      if (action === "reload") {
        await contents.page.sendCommand("Page.reload");
      } else {
        const history = await contents.page.sendCommand("Page.getNavigationHistory");
        const entry = history.entries?.[history.currentIndex + (action === "go_back" ? -1 : 1)];
        if (!entry)
          return { ok: false, error: `there is no page to ${action.replace("go_", "go ")} to` };
        await contents.page.sendCommand("Page.navigateToHistoryEntry", { entryId: entry.id });
      }
      await contents.settled(deadlineAt, { atLeastMs: 150 });
      return { ok: true, url: contents.getURL(), title: contents.getTitle() };
    },
  };
}

/**
 * The agent's operations on one session's Mac Chrome tab, shaped like the
 * desktop bridge's results so the renderer's relay reads them unchanged.
 */
function createMacChromeAgent(contents) {
  const registry = macChromeRegistry(contents);
  const entry = { view: { webContents: contents } };
  return {
    async navigate(url, { deadlineAt }) {
      const verdict = await checkAgentNavigation(url, {});
      if (!verdict?.ok) return { ok: false, error: verdict?.error ?? "navigation refused" };
      const answer = await contents.page.sendCommand("Page.navigate", { url });
      if (answer.errorText) return { ok: false, error: answer.errorText };
      contents.loading = true;
      await contents.settled(deadlineAt);
      return { ok: true };
    },
    async screenshot() {
      const shot = await contents.page.sendCommand("Page.captureScreenshot", {
        format: "jpeg",
        quality: SCREENSHOT_QUALITY,
      });
      return { ok: true, dataUrl: `data:image/jpeg;base64,${shot.data}` };
    },
    async perform(action, params, { deadlineAt }) {
      const agent = await performAgentBrowserAction(registry, entry, "mac-chrome", action, params, {
        agentContextFor: () => ({ agentRequested: true }),
        deadlineAt,
      });
      if (agent) return agent;
      // snapshot, and the basic click/type scripts, as browserIpc's fallback.
      const { provenance: _provenance, ...actionParams } = params ?? {};
      const result = await contents.executeJavaScript(
        buildBrowserActionScript(action, actionParams),
        false,
      );
      return { ok: true, result: typeof result === "string" ? result : JSON.stringify(result) };
    },
  };
}

module.exports = { MacChromePageContents, createMacChromeAgent };
