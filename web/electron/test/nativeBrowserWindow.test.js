const { test } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const {
  currentBrowserPage,
  nativeBrowserPreviewEnabled,
  openNativeBrowserWindow,
} = require("../src/nativeBrowserWindow");

test("the preview requires an explicit switch on an unpackaged macOS 26+ shell", () => {
  const input = { packaged: false, platform: "darwin", systemVersion: "26.7.3", requested: true };
  assert.ok(nativeBrowserPreviewEnabled(input));
  for (const override of [
    { packaged: true },
    { platform: "linux" },
    { systemVersion: "15.7" },
    { requested: false },
  ]) {
    assert.equal(nativeBrowserPreviewEnabled({ ...input, ...override }), false);
  }
});

test("only the current user-owned web page can seed a native window", () => {
  const registry = (url, agentContext = null, destroyed = false) => ({
    activeConversationId: () => "current",
    get: (id) =>
      id === "current" && {
        agentContext,
        view: { webContents: { getURL: () => url, isDestroyed: () => destroyed } },
      },
  });
  const page = "https://browser.example/page";
  assert.equal(currentBrowserPage(registry(page)), page);
  assert.equal(currentBrowserPage(registry(page, { revoked: false })), "");
  assert.equal(currentBrowserPage(registry(page, null, true)), "");
  assert.equal(currentBrowserPage(registry("file:///test.html")), "");
  assert.equal(currentBrowserPage(registry("https://user:secret@browser.example/")), "");
  assert.equal(currentBrowserPage(undefined), "");
});

test("mount before showing the window and dispose of a failed mount", () => {
  const handle = Buffer.alloc(8);
  const events = [];
  let fail = false;
  class Window extends EventEmitter {
    getNativeWindowHandle() {
      return handle;
    }
    isDestroyed() {
      return false;
    }
    show() {
      events.push("show");
    }
    destroy() {
      events.push("destroy");
    }
  }
  const options = {
    BrowserWindow: Window,
    initialUrl: "https://browser.example/page",
    dialog: { showErrorBox: (_title, error) => events.push(error) },
    loadAddon: () => ({
      mount(view, _host, url) {
        assert.equal(view, handle);
        assert.equal(url, options.initialUrl);
        events.push("mount");
        if (fail) throw new Error("mount failed");
      },
    }),
  };
  openNativeBrowserWindow(options).emit("closed");
  fail = true;
  assert.equal(openNativeBrowserWindow(options), null);
  assert.deepEqual(events, ["mount", "show", "mount", "destroy", "mount failed"]);
});

const { createNativePaneBackend } = require("../src/nativeBrowserPane");
const { publicEndpoint, startNativeBrowserProxy } = require("../src/nativeBrowserProxy");
const { createBrowserViewRegistry } = require("../src/browserViewRegistry");
const { createBrowserViewBoundsController } = require("../src/browserViewBounds");

test("chat-link and agent pages use independent native tabs, share a conversation profile, and survive a switch", async () => {
  const panes = [],
    commands = [],
    sent = [];
  let stopped = 0,
    closed = 0;
  const addon = {
    createPane(_parent, _host, _port, _secret, partition, receive) {
      const pane = { partition, receive };
      panes.push(pane);
      return pane;
    },
    paneCommand(pane, json) {
      commands.push([pane, json ? JSON.parse(json) : "close"]);
    },
    stopSession() {
      stopped++;
    },
  };
  const backend = createNativePaneBackend({
    win: { getNativeWindowHandle: () => Buffer.alloc(8) },
    session: { fromPartition: () => ({ resolveProxy: async () => "DIRECT" }) },
    resources: { addonPath: "addon", hostPath: "host" },
    loadAddon: () => addon,
    startProxy: async () => ({
      port: 1234,
      password: "test",
      close() {
        closed++;
      },
    }),
  });
  const registry = createBrowserViewRegistry({
    nativePanes: backend,
    WebContentsViewCtor: () => {
      throw Error("unexpected fallback");
    },
    createBoundsController: createBrowserViewBoundsController,
    attachToHost: (view) => view.setAttached(true),
    detachFromHost: (view) => view.setAttached(false),
    sendToRenderer: (...args) => sent.push(args),
  });
  const user = "browser-tab:session:link",
    agent = "session";
  for (const id of [user, agent]) {
    await registry.prepareBrowserView(id, "https://example.com", {});
    assert.ok(
      registry.openOrNavigate(
        id,
        "https://example.com",
        { x: 12, y: 24, width: 400, height: 300 },
        { agent: true },
      ).ok,
    );
    registry.setActive(id);
  }
  await assert.rejects(
    registry.prepareBrowserView(user, "http://localhost", {}),
    /Electron networking/,
  );
  assert.equal(panes.length, 2);
  assert.equal(panes[0].partition, panes[1].partition);
  assert.ok(
    commands.some(([pane, cmd]) => pane === panes[0] && cmd.op === "visible" && !cmd.value),
  );
  assert.ok(
    commands.some(([pane, cmd]) => pane === panes[1] && cmd.op === "bounds" && cmd.width === 400),
  );
  const wc = registry.get(agent).view.webContents;
  panes[1].receive(
    JSON.stringify({
      kind: "state",
      state: { url: "https://example.com", live: true, loading: false },
    }),
  );
  const read = wc.executeJavaScript("document.title");
  const [page, command] = commands.at(-1);
  assert.equal(page, panes[1]);
  assert.equal(command.method, "Runtime.evaluate");
  panes[1].receive(
    JSON.stringify({
      kind: "reply",
      id: command.id,
      result: JSON.stringify({ result: { value: "Example" } }),
    }),
  );
  assert.equal(await read, "Example");
  registry.setSuppressed(true);
  assert.equal(commands.at(-1)[1].value, false);
  registry.setActive(user);
  registry.setSuppressed(false);
  assert.equal(commands.filter(([, cmd]) => cmd.op === "navigate").length, 2);
  const pending = wc.capturePage();
  registry.closeAll();
  await assert.rejects(pending, /closed/);
  assert.equal(stopped, 1);
  assert.equal(closed, 1);
  assert.equal(commands.filter(([, cmd]) => cmd === "close").length, 2);
});

test("native network routing connects only to a verified public address on a direct route", async () => {
  let endpoints = [{ address: "1.1.1.1" }];
  let route = "DIRECT";
  const network = { resolveHost: async () => ({ endpoints }), resolveProxy: async () => route };
  const url = new URL("https://example.com");
  assert.equal(await publicEndpoint(url, network), "1.1.1.1");
  endpoints = [...endpoints, { address: "10.1.2.3" }];
  await assert.rejects(publicEndpoint(url, network));
  await assert.rejects(publicEndpoint(new URL("http://localhost"), network));
  endpoints = [{ address: "1.1.1.1" }];
  route = "PROXY proxy.example:8080; DIRECT";
  await assert.rejects(publicEndpoint(url, network));
  const proxy = await startNativeBrowserProxy(network);
  try {
    const http = require("node:http");
    const status = await new Promise((resolve, reject) => {
      http
        .get({ host: "127.0.0.1", port: proxy.port, path: url.href }, (response) => {
          response.resume();
          resolve(response.statusCode);
        })
        .on("error", reject);
    });
    assert.equal(status, 407);
  } finally {
    proxy.close();
  }
});

test("consented loopback previews and mandatory system proxies retain the Electron backend", async () => {
  const backend = createNativePaneBackend({
    session: { fromPartition: () => ({ resolveProxy: async () => "PROXY proxy.example:8080" }) },
    startProxy: () => {
      throw Error("unexpected native proxy");
    },
  });
  for (const [partition, url, local] of [
    ["a", "http://localhost", true],
    ["b", "https://example.com", false],
  ]) {
    await backend.prepare(partition, url, local);
    assert.equal(backend.make(partition), null);
  }
  backend.clear();
});
