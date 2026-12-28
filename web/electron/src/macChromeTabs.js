"use strict";

// Which session owns each tab of one Mac Chrome, with the runner's TabOwnership
// semantics (omnigent/runner/chrome_browser.py): a session works in its own
// tabs, a pop-up belongs to the session whose tab opened it, and a tab no
// session owns goes to the next session that needs one. Ownership lives as
// long as the Chrome connection: a restarted Chrome gives every session a
// fresh tab, and a pipe-launched Chrome never outlives the app, so nothing is
// persisted.

const { EventEmitter } = require("node:events");

const PAGE = "page";

class MacChromeTabs extends EventEmitter {
  constructor(connection, { log = () => {} } = {}) {
    super();
    this.connection = connection;
    this.log = log;
    this.infos = new Map();
    this.owners = new Map();
    this.bySession = new Map();
    this.shown = new Map();
    this.lastUsed = new Map();
    this.chain = Promise.resolve();
    this.ready = null;
    this.closed = false;
    connection.on("event", (method, params, sessionId) => {
      if (!sessionId) this.onTargetEvent(method, params);
    });
    connection.once("close", () => {
      this.closed = true;
      const sessions = [...this.bySession.keys()];
      this.bySession.clear();
      this.owners.clear();
      this.emit("reset", sessions);
    });
  }

  /** Discover the browser's targets; resolves once the current ones are known. */
  start() {
    this.ready ??= (async () => {
      await this.connection.send("Target.setDiscoverTargets", { discover: true });
      const { targetInfos = [] } = await this.connection.send("Target.getTargets");
      for (const info of targetInfos) this.remember(info);
    })().catch((error) => {
      // The next start tries again on the same connection.
      this.ready = null;
      throw error;
    });
    return this.ready;
  }

  remember(info) {
    if (info?.type !== PAGE) return;
    const known = this.infos.get(info.targetId);
    this.infos.set(info.targetId, { ...known, ...info });
    // A pop-up belongs to the session whose tab opened it.
    if (!known && info.openerId && this.owners.has(info.openerId)) {
      this.assign(info.targetId, this.owners.get(info.openerId), { openedByPage: true });
    }
  }

  onTargetEvent(method, params) {
    if (method === "Target.targetCreated" || method === "Target.targetInfoChanged") {
      const owner = this.owners.get(params.targetInfo?.targetId);
      this.remember(params.targetInfo);
      if (owner) this.emit("changed", owner);
    } else if (method === "Target.targetDestroyed") {
      this.forget(params.targetId);
    }
  }

  assign(targetId, sessionId, { openedByPage = false } = {}) {
    this.owners.set(targetId, sessionId);
    let tabs = this.bySession.get(sessionId);
    if (!tabs) {
      tabs = new Map();
      this.bySession.set(sessionId, tabs);
    }
    tabs.set(targetId, { openedByPage });
    this.emit("changed", sessionId);
  }

  forget(targetId) {
    this.infos.delete(targetId);
    const sessionId = this.owners.get(targetId);
    if (sessionId === undefined) return;
    this.owners.delete(targetId);
    this.bySession.get(sessionId)?.delete(targetId);
    if (this.shown.get(sessionId) === targetId) this.shown.delete(sessionId);
    if (this.lastUsed.get(sessionId) === targetId) this.lastUsed.delete(sessionId);
    this.emit("changed", sessionId);
  }

  // Ownership changes one at a time, so a tab being created is never adopted by another session.
  serially(fn) {
    const run = this.chain.then(async () => {
      await this.start();
      if (this.closed) throw new Error("Mac Chrome closed");
      return fn();
    });
    this.chain = run.catch(() => {});
    return run;
  }

  /** The session's tabs, oldest first. */
  sessionTabs(sessionId) {
    return [...(this.bySession.get(sessionId)?.entries() ?? [])].map(([targetId, tab]) => {
      const info = this.infos.get(targetId) ?? {};
      return {
        targetId,
        url: info.url ?? "",
        title: info.title ?? "",
        openedByPage: tab.openedByPage,
      };
    });
  }

  ownerOf(targetId) {
    return this.owners.get(targetId) ?? null;
  }

  /** The session's first tab; a tab no session owns, else a new blank one, when it has none. */
  ensureSessionTab(sessionId) {
    return this.serially(async () => {
      const own = this.bySession.get(sessionId);
      if (own && own.size > 0) return own.keys().next().value;
      const unowned = [...this.infos.values()].find(
        (info) => info.type === PAGE && !this.owners.has(info.targetId),
      );
      if (unowned) {
        this.assign(unowned.targetId, sessionId);
        return unowned.targetId;
      }
      return this.create(sessionId, "about:blank");
    });
  }

  /** Open a new tab for the session. Navigating it anywhere but about:blank is the caller's. */
  openTab(sessionId) {
    return this.serially(() => this.create(sessionId, "about:blank"));
  }

  async create(sessionId, url) {
    // A window of its own, so it stays visible (unthrottled) while other sessions act in theirs.
    const { targetId } = await this.connection.send("Target.createTarget", {
      url,
      newWindow: true,
    });
    this.infos.set(targetId, { ...this.infos.get(targetId), targetId, type: PAGE, url });
    this.assign(targetId, sessionId);
    return targetId;
  }

  /** Close one of the session's tabs; another session's tab is refused. */
  closeTab(sessionId, targetId) {
    return this.serially(async () => {
      if (this.owners.get(targetId) !== sessionId) {
        throw new Error("That tab belongs to another session");
      }
      await this.connection.send("Target.closeTarget", { targetId });
      this.forget(targetId);
    });
  }

  /** The tab the session's Chrome browser tab shows, which the agent then acts in. */
  setShownTab(sessionId, targetId) {
    if (this.owners.get(targetId) !== sessionId) return false;
    if (this.shown.get(sessionId) !== targetId) {
      this.shown.set(sessionId, targetId);
      // The viewer follows the shown tab, so an agent's pick of an existing tab must be heard.
      this.emit("changed", sessionId);
    }
    return true;
  }

  markUsed(sessionId, targetId) {
    if (this.owners.get(targetId) === sessionId) this.lastUsed.set(sessionId, targetId);
  }

  /** Where the agent acts: the shown tab, else the one it used last, else the session's first. */
  async agentTab(sessionId) {
    const own = this.bySession.get(sessionId);
    for (const candidate of [this.shown.get(sessionId), this.lastUsed.get(sessionId)]) {
      if (candidate && own?.has(candidate)) return candidate;
    }
    return this.ensureSessionTab(sessionId);
  }
}

module.exports = { MacChromeTabs };
