const { EventEmitter } = require("node:events");
const { startNativeBrowserProxy } = require("./nativeBrowserProxy");
const { isDirectOnly, isLoopbackPreviewUrl } = require("./browserUrlPolicy");

// Implements the page operations used by browserIpc and the agent input adapter.
// Native handles and debugger commands stay in the desktop main process.
class NativeBrowserContents extends EventEmitter {
  constructor({ addon, parent, hostPath, proxy, partition, nativeImage, openTab }) {
    super();
    this.addon = addon;
    this.nativeImage = nativeImage;
    this.openTab = openTab;
    this.pending = new Map();
    this.nextId = 0;
    this.state = { url: "", title: "", loading: true, live: false };
    this.handle = addon.createPane(
      parent,
      hostPath,
      proxy.port,
      proxy.password,
      partition,
      (json) => {
        if (this.handle) this.receive(JSON.parse(json));
      },
    );
    this.navigationHistory = {
      canGoBack: () => !!this.state.back,
      canGoForward: () => !!this.state.forward,
      goBack: () => this.send("back"),
      goForward: () => this.send("forward"),
      getActiveIndex: () => this.state.history?.currentIndex ?? -1,
      length: () => this.state.history?.entries.length ?? 0,
      getEntryAtIndex: (index) => this.state.history?.entries[index],
    };
    let attached = false;
    this.debugger = Object.assign(new EventEmitter(), {
      isAttached: () => attached,
      attach: () => {
        attached = true;
      },
      detach: () => {
        attached = false;
      },
      sendCommand: (method, params) => this.command(method, params),
    });
  }

  receive(event) {
    if (event.kind === "reply") {
      const operation = this.pending.get(event.id);
      if (!operation) return;
      this.pending.delete(event.id);
      clearTimeout(operation.timer);
      if (event.error) operation.reject(Error(event.error));
      else {
        try {
          operation.resolve(event.png ?? JSON.parse(event.result));
        } catch (error) {
          operation.reject(error);
        }
      }
    } else if (event.kind === "debugger") {
      if (this.debugger.isAttached())
        this.debugger.emit("message", {}, event.method, JSON.parse(event.params));
    } else if (event.kind === "popup") {
      this.openTab(event.url);
    } else if (event.kind === "blocked") {
      this.emit("native-navigation-blocked", event.url, event.error);
    } else if (event.kind === "state") {
      const previous = this.state;
      this.state = event.state;
      if (this.state.failure) {
        this.failPending(this.state.failure);
        this.emit("did-fail-load", {}, -2, this.state.failure, this.state.url, true);
      } else if (this.state.live && !previous.live) {
        for (const [id, operation] of this.pending) {
          if (!operation.dispatched) this.dispatch(id, operation);
        }
      }
      if (this.state.loading && !previous.loading)
        this.emit("did-start-navigation", {}, this.state.url, false, true);
      if (
        this.state.url !== previous.url ||
        this.state.history?.currentIndex !== previous.history?.currentIndex
      ) {
        this.emit("did-navigate", {}, this.state.url);
      }
      if (this.state.title !== previous.title)
        this.emit("page-title-updated", {}, this.state.title);
      if (previous.loading && !this.state.loading) {
        this.emit("did-finish-load");
        this.emit("did-stop-loading");
      }
    }
  }

  send(op, args = {}) {
    if (!this.handle) throw Error("Browser tab closed");
    this.addon.paneCommand(this.handle, JSON.stringify({ ...args, op }));
  }

  dispatch(id, operation) {
    operation.dispatched = true;
    this.send(operation.op, { ...operation.args, id });
  }

  request(op, args) {
    if (!this.handle || this.state.failure)
      return Promise.reject(Error(this.state.failure || "Browser tab closed"));
    return new Promise((resolve, reject) => {
      const id = ++this.nextId;
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(Error("Native browser tab timed out"));
      }, 30_000);
      const operation = { op, args, resolve, reject, timer, dispatched: false };
      this.pending.set(id, operation);
      if (this.state.live) this.dispatch(id, operation);
    });
  }

  command(method, params = {}) {
    return this.request("command", { method, params: JSON.stringify(params) });
  }
  async executeJavaScript(expression, userGesture = false) {
    const result = await this.command("Runtime.evaluate", {
      expression,
      returnByValue: true,
      awaitPromise: true,
      userGesture,
    });
    if (result.exceptionDetails)
      throw Error(result.exceptionDetails.exception?.description ?? result.exceptionDetails.text);
    return result.result?.value;
  }
  async capturePage(rect) {
    const png = await this.request("snapshot", {});
    const image = this.nativeImage.createFromBuffer(Buffer.from(png, "base64"));
    return rect ? image.crop(rect) : image;
  }
  loadURL(url) {
    if (url === "about:blank") return this.clearDocument();
    this.send("navigate", { url });
  }
  async clearDocument() {
    const result = await this.command("Page.navigate", { url: "about:blank" });
    if (result.errorText || !(await this.executeJavaScript("location.href === 'about:blank'"))) {
      throw Error("Unable to clear the native browser page");
    }
  }
  getURL() {
    return this.state.url;
  }
  getTitle() {
    return this.state.title;
  }
  isLoading() {
    return !this.state.failure && (!this.state.live || this.state.loading);
  }
  isLoadingMainFrame() {
    return this.isLoading();
  }
  isDestroyed() {
    return !this.handle;
  }
  isFocused() {
    return !!this.handle && this.addon.paneFocused(this.handle);
  }
  getZoomFactor() {
    return 1;
  }
  stop() {
    this.send("stop");
  }
  reload() {
    this.send("reload");
  }
  focus() {
    this.send("focus");
  }
  isDevToolsOpened() {
    return false;
  }
  openDevTools() {
    this.send("devTools");
  }

  failPending(message) {
    for (const { reject, timer } of this.pending.values()) {
      clearTimeout(timer);
      reject(Error(message));
    }
    this.pending.clear();
  }
  close() {
    if (!this.handle) return;
    this.addon.paneCommand(this.handle);
    this.handle = null;
    this.failPending("Browser tab closed");
    this.emit("destroyed");
  }
}

function createNativeBrowserPane(options) {
  const webContents = new NativeBrowserContents(options);
  let bounds = { x: 0, y: 0, width: 0, height: 0 };
  let attached = false,
    visible = false;
  const update = () => webContents.send("visible", { value: attached && visible });
  return {
    webContents,
    nativeBrowserPane: true,
    setAttached(value) {
      attached = value;
      update();
    },
    setVisible(value) {
      visible = value;
      update();
    },
    setBounds(value) {
      bounds = { ...value };
      webContents.send("bounds", value);
    },
    getBounds() {
      return { ...bounds };
    },
    renderOffscreen() {
      webContents.send("offscreen");
    },
  };
}

// Pick once per conversation so a login remains shared across its tabs.
// Local-preview grants and system proxies continue through Electron's network stack.
function createNativePaneBackend({
  win,
  session,
  nativeImage,
  resources,
  loadAddon = require,
  startProxy = startNativeBrowserProxy,
}) {
  const partitions = new Map();
  let runtime;
  let generation = 0;

  async function prepare(partition, url, localAccess) {
    const existing = partitions.get(partition);
    if (existing) {
      const backend = await existing.choice;
      if (
        backend &&
        url &&
        (isLoopbackPreviewUrl(url) ||
          !isDirectOnly(await session.fromPartition(partition).resolveProxy(url)))
      ) {
        throw Error(
          "This page needs Electron networking. Reopen the preview without --owl-browser-tabs to visit it.",
        );
      }
      existing.backend = backend;
      return;
    }
    const current = generation;
    const choice = (async () => {
      const network = session.fromPartition(partition);
      if (
        localAccess ||
        isLoopbackPreviewUrl(url) ||
        (url && !isDirectOnly(await network.resolveProxy(url)))
      )
        return null;
      if (generation !== current) return null;
      if (!runtime) {
        const addon = loadAddon(resources.addonPath);
        runtime = startProxy(network)
          .then((proxy) => ({ addon, proxy }))
          .catch((error) => {
            if (generation === current) runtime = null;
            throw error;
          });
      }
      return runtime;
    })();
    partitions.set(partition, { choice });
    const slot = partitions.get(partition);
    try {
      slot.backend = await slot.choice;
    } catch (error) {
      if (partitions.get(partition) === slot) partitions.delete(partition);
      throw error;
    }
  }

  function make(partition, openTab) {
    const backend = partitions.get(partition)?.backend;
    if (!backend) return null;
    return createNativeBrowserPane({
      ...backend,
      partition,
      parent: win.getNativeWindowHandle(),
      hostPath: resources.hostPath,
      nativeImage,
      openTab,
    });
  }
  function clear() {
    generation++;
    if (runtime) {
      void runtime.then(
        ({ addon, proxy }) => {
          try {
            addon.stopSession(proxy.port);
          } finally {
            proxy.close();
          }
        },
        () => {},
      );
    }
    runtime = null;
    partitions.clear();
  }
  return { prepare, make, clear };
}

module.exports = { createNativeBrowserPane, createNativePaneBackend };
