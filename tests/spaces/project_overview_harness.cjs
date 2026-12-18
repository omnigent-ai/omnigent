// Runs the starter page's script against a small fake DOM and SDK client.
// Usage: node project_overview_harness.cjs PAGE.js SCENARIO.json; prints a JSON list of snapshots.
const fs = require("node:fs");
const vm = require("node:vm");
const flush = async () => { for (let i = 0; i < 20; i += 1) await new Promise((r) => setImmediate(r)); };

class El {
  constructor(tag) { this.nodeType = 1; this.tagName = tag; this.children = []; this.attrs = {}; this.className = ""; this.listeners = {}; this._text = ""; }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(t, f) { this.listeners[t] = f; }
  append(...kids) { kids.forEach((k) => this.children.push(typeof k === "string" ? { text: k } : k)); }
  replaceChildren(...kids) { this.children = []; this.append(...kids); }
  set innerHTML(v) { this.content = { firstChild: new El("svg") }; this.content.firstChild.className = "svg"; }
  get text() { return this.children.map((c) => (c.text !== undefined ? c.text : c.text_ ?? c.allText)).join(" "); }
  get allText() { return this.children.map((c) => (c.text !== undefined ? c.text : c.allText)).join(" "); }
  all() { return this.children.flatMap((c) => (c.children ? [c, ...c.all()] : [])); }
  has(cls) { return this.all().filter((e) => e.className.split(" ").includes(cls)); }
}
const doc = {
  visibilityState: "visible",
  listeners: {},
  createElement: (tag) => new El(tag),
  createTextNode: (text) => ({ text }),
  getElementById: () => root,
  addEventListener(type, fn) { this.listeners[type] = fn; },
};
const root = new El("main");
let timers = [];
let reads = 0;
const scenario = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const now = Math.floor(Date.now() / 1000);
function makeError(code) {
  return Object.assign(new Error(code), { name: "OmnigentError", code, omnigent: true });
}
const script = {
  steps: scenario.reads.slice(),
};
const client = {
  tickets: {
    canRead: scenario.canRead !== false,
    async summary() {
      reads += 1;
      const step = script.steps.length > 1 ? script.steps.shift() : script.steps[0];
      if (step.error) throw step.error === "network" ? new TypeError("Failed to fetch") : makeError(step.error);
      return { stages: step.stages.map((s) => ({ ...s, outcome: s.outcome || null, more: false, count: s.count ?? 0 })) };
    },
    async list({ stageId }) {
      const items = (scenario.items || []).filter((t) => t.stageId === stageId)
        .map((t, i) => ({ id: "t" + i + stageId, number: i + 1, needsInput: false, assignee: null, ownedByViewer: false, ownerKey: null, ...t, updatedAt: now - (t.ago ?? 60) }));
      return { items, nextCursor: null };
    },
  },
};
let hostVisible = !scenario.startHidden;
const visibilityListeners = [];
client.ui = scenario.visibilityApi ? {
  get visible() { return hostVisible; },
  onVisibilityChange(fn) { visibilityListeners.push(fn); return () => {}; },
} : {};
const sandbox = {
  document: doc,
  Date, Math, Set, Promise, TypeError, Error, Object, console,
  setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
  clearTimeout: (id) => { if (timers[id - 1]) timers[id - 1] = null; },
  window: { omnigent: { connect: async () => client, isOmnigentError: (e) => Boolean(e && e.omnigent) } },
};
sandbox.window.document = doc;
vm.createContext(sandbox);

const out = [];
const armed = () => timers.filter(Boolean).length;
const snap = (label) => out.push({ label, text: root.allText, tiles: root.has("ov-tile").length, sections: root.has("ov-section").length, skeleton: root.has("ov-skel").length > 0, timers: armed(), busy: root.attrs["aria-busy"] });
async function fire() {
  const pending = timers.filter(Boolean); timers = [];
  pending.forEach((t) => t.fn()); await flush();
}
(async () => {
  vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), sandbox);
  await flush();
  snap("first");
  let index = 0;
  for (const action of scenario.actions || []) {
    if (action === "fire") await fire();
    else if (action === "hostHide") { hostVisible = false; visibilityListeners.forEach((f) => f(false)); await flush(); }
    else if (action === "hostShow") { hostVisible = true; visibilityListeners.forEach((f) => f(true)); await flush(); }
    else if (action === "hide") doc.visibilityState = "hidden";
    else if (action === "show") { doc.visibilityState = "visible"; doc.listeners.visibilitychange(); await flush(); }
    snap(action + "#" + index);
    index += 1;
  }
  out.push({ label: "reads", count: reads });
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e); process.exit(1); });
