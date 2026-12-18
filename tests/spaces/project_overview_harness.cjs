// Runs the starter page against the real SDK runtime and the preview's stand-in host.
// The page gets a small fake DOM and a manual clock; the SDK talks to the host over a real
// MessageChannel, so request budgets, pagination and errors come from the SDK and the host.
// Usage: node project_overview_harness.cjs SCENARIO.json; prints a JSON list of snapshots.
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const scenario = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const flush = async () => { for (let i = 0; i < 4; i += 1) await sleep(25); };

class El {
  constructor(tag) {
    this.nodeType = 1; this.tagName = tag; this.children = []; this.attrs = {};
    this.className = ""; this.listeners = {};
  }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(t, f) { this.listeners[t] = f; }
  append(...kids) { kids.forEach((k) => this.children.push(typeof k === "string" ? { text: k } : k)); }
  replaceChildren(...kids) { this.children = []; this.append(...kids); }
  set innerHTML(v) { this.content = { firstChild: new El("svg") }; this.content.firstChild.className = "svg"; }
  get allText() { return this.children.map((c) => (c.text !== undefined ? c.text : c.allText)).join(" "); }
  all() { return this.children.flatMap((c) => (c.children ? [c, ...c.all()] : [])); }
  has(cls) { return this.all().filter((e) => e.className.split(" ").includes(cls)); }
}

// The host side: the stand-in under test, with the window it listens on.
const hostListeners = [];
globalThis.window = { addEventListener(type, fn) { if (type === "message") hostListeners.push(fn); }, postMessage() {} };
let mountedFrame = null;
globalThis.document = {
  createElement(tag) { return { tagName: tag, style: {}, setAttribute(k, v) { this[k] = v; } }; },
  body: { appendChild(el) { mountedFrame = el; } },
};
vm.runInThisContext(fs.readFileSync(path.join(scenario.scriptsDir, "fake_host.js"), "utf8"));
const host = globalThis.window.OmnigentPreviewHost;

// The frame side: the SDK runtime in its own context with real timers.
const frameListeners = [];
let heldHello = null; // with `holdHello`, the host hears the frame's hello only on "handshake"
const deliverToHost = (data) => hostListeners.forEach((fn) => fn({ data, source: contentWindow }));
const frameParent = {
  postMessage(data) {
    if (scenario.holdHello && data.type === scenario.contract.bootstrapConfig.helloType && !heldHello) {
      heldHello = data;
      return;
    }
    deliverToHost(data);
  },
};
frameParent.parent = frameParent;
const contentWindow = {
  postMessage(message, _origin, transfer) {
    frameListeners.forEach((fn) => fn({ data: message, source: frameParent, ports: transfer || [] }));
  },
};
const config = { ...scenario.contract.bootstrapConfig, frameId: "space", nonce: "page-nonce" };
host.mount({
  contract: scenario.contract, frameId: "space", nonce: "page-nonce",
  srcdoc: "", context: scenario.context, seed: scenario.seed,
});
mountedFrame.contentWindow = contentWindow;
if (scenario.failures) host.configure({ failures: scenario.failures });
if (scenario.hostSetup) host.configure(scenario.hostSetup);
if (scenario.latencyMs) host.configure({ latencyMs: scenario.latencyMs });
const frameWindow = {
  parent: frameParent,
  addEventListener(type, fn) { if (type === "message") frameListeners.push(fn); },
  removeEventListener() {},
};
// One document for the SDK runtime and the page; with `legacyHost` the visibility members are hidden, as on
// a host from before they existed.
const doc = {
  visibilityState: "visible", listeners: {},
  createElement: (tag) => new El(tag),
  createTextNode: (text) => ({ text }),
  getElementById: () => root,
  // The SDK and the page listen on the same document, as in a real frame.
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
};
const root = new El("main");
const frameContext = vm.createContext({
  window: frameWindow, document: doc,
  crypto: globalThis.crypto, TextEncoder, AbortController, clearTimeout,
  // The SDK waits 10 s for the host; the test shortens only that wait.
  setTimeout: (fn, ms) => setTimeout(fn, ms === 10000 ? 300 : ms),
});
vm.runInContext(`(${scenario.runtime})(${JSON.stringify(config)});`, frameContext);

let timers = [];
const delays = []; // every delay the page asked of its clock, in order
const sdk = frameWindow.omnigent;
const pageSdk = scenario.legacyHost
  ? Object.freeze({
    ...sdk,
    connect: async () => {
      const client = await sdk.connect();
      const { visible, onVisibilityChange, ...ui } = client.ui; // eslint-disable-line no-unused-vars
      return Object.freeze({ ...client, ui: Object.freeze(ui) });
    },
  })
  : sdk;
const pageContext = vm.createContext({
  document: doc, Date, Math, Set, Promise, TypeError, Error, Object, console,
  setTimeout: (fn, ms) => { timers.push({ fn, ms }); delays.push(ms); return timers.length; },
  clearTimeout: (id) => { if (timers[id - 1]) timers[id - 1] = null; },
  window: { omnigent: pageSdk },
});

const ticketReads = () => host.received().filter((r) => r.method.startsWith("tickets.v1.")).length;
const snap = (label) => ({
  label, text: root.allText,
  tiles: root.has("ov-tile").map((t) => t.allText.replace(/\s+/g, " ").trim()),
  sections: root.has("ov-section").length,
  rows: root.has("ov-row").length,
  sectionTexts: root.has("ov-section").map((e) => e.allText.replace(/\s+/g, " ").trim()),
  skeleton: root.has("ov-skel").length > 0,
  timers: timers.filter(Boolean).length,
  delays: delays.slice(),
  reads: ticketReads(),
  listPeak: host.peakPending("tickets.v1.list"),
});
function click(text) {
  const button = root.all().find((e) => e.tagName === "button" && e.allText.includes(text));
  if (!button) throw new Error("no button: " + text);
  button.listeners.click();
}

(async () => {
  const out = [];
  vm.runInContext(fs.readFileSync(scenario.page, "utf8"), pageContext);
  await flush();
  out.push(snap("first"));
  let index = 0;
  for (const action of scenario.actions || []) {
    const name = typeof action === "string" ? action : Object.keys(action)[0];
    if (name === "fire") {
      const pending = timers.filter(Boolean); timers = [];
      pending.forEach((t) => t.fn());
    } else if (name === "hostHide") host.configure({ hidden: true });
    else if (name === "hostShow") host.configure({ hidden: false });
    else if (name === "hide") { doc.visibilityState = "hidden"; (doc.listeners.visibilitychange || []).forEach((fn) => fn()); }
    else if (name === "show") { doc.visibilityState = "visible"; (doc.listeners.visibilitychange || []).forEach((fn) => fn()); }
    else if (name === "host") host.configure(action.host);
    else if (name === "click") click(action.click);
    else if (name === "wait") await sleep(action.wait);
    else if (name === "handshake") deliverToHost(heldHello);
    await flush();
    out.push(snap(name + "#" + index));
    index += 1;
  }
  console.log(JSON.stringify(out));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
