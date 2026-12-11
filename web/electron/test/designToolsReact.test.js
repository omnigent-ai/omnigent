// What React says about an element the design tools hold (src/designToolsReact.mjs), read
// across the page's two worlds by main (src/designTools.js): the tools' isolated world is a
// JSDOM window, and the page's own world a separate context on the same document.

const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const { afterEach, beforeEach, describe, it } = require("node:test");
const vm = require("node:vm");
const { JSDOM } = require("jsdom");

const { runInPage } = require("./browserInputFakes");
const { createDesignTools } = require("../src/designTools");
const { hitTestScript } = require("../src/designToolsPage.mjs");
const { elementRectScript, reactDetails } = require("../src/designToolsReact.mjs");

const wait = (ms) =>
  new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
/** Wait until `done()` holds (each look a few ms apart), failing after `ms`. */
async function eventually(done, ms = 1000) {
  const until = Date.now() + ms;
  while (!done()) {
    if (Date.now() > until) throw new Error("timed out waiting");
    // oxlint-disable-next-line no-await-in-loop -- look again, a few ms on
    await wait(5);
  }
}

// Main's own timers don't keep the process alive: this does, while a test awaits one.
let alive;
beforeEach(() => {
  alive = setInterval(() => {}, 1000);
});
afterEach(() => clearInterval(alive));

/**
 * A stand-in React bridge (the app ships the real one): it answers with what it was asked
 * about, and steps out from the heading to its <main>. `hang` never answers.
 */
// Like the real one, loading it again changes nothing.
const BRIDGE = `window.omnigentReact || Object.defineProperty(window, "omnigentReact", { value: { version: 1,
  describe: async (el, options) => window.hang ? new Promise(() => {}) : ({
    components: [el.id === "app" ? "App" : "Heading"],
    ...(options && options.brief ? {} : { source: { file: "src/" + el.tagName.toLowerCase() + ".tsx", line: 3 } }),
    ...(el.id === "app" ? {} : { enclosing: true }) }),
  enclosingComponentElement: (el) => el.id === "app" ? null : document.getElementById("app"),
} });`;

/** A page whose heading, in its <main>, React rendered (a dev build, unless `prod`). */
function reactPage({ prod = false, react = true, ...options } = {}) {
  const { window } = new JSDOM(
    "<body><main id=app><h1 id=heading>Welcome back</h1></main></body>",
    { runScripts: "outside-only" },
  );
  const { document } = window;
  document.elementFromPoint = () => document.getElementById("heading");
  // The page's own world: the same document, its own globals.
  const pageWorld = vm.createContext({ document, setTimeout, clearTimeout });
  vm.runInContext("var window = globalThis;", pageWorld);
  if (react) {
    // React's fiber, as React sets it on the nodes it renders: in the page's world.
    pageWorld.fiber = prod ? { tag: 5 } : { tag: 5, _debugOwner: null };
    vm.runInContext('document.getElementById("heading")["__reactFiber$abc"] = fiber;', pageWorld);
  }
  const webContents = Object.assign(new EventEmitter(), {
    codes: [],
    pageCodes: [],
    pageWorld,
    getZoomFactor: () => 1,
    isDestroyed: () => false,
    executeJavaScript: async (code) => {
      webContents.pageCodes.push(code);
      return vm.runInContext(code, pageWorld);
    },
    executeJavaScriptInIsolatedWorld: async (_world, [{ code }]) => {
      webContents.codes.push(code);
      return runInPage(window, code);
    },
  });
  const view = Object.assign(new EventEmitter(), {
    webContents,
    getBounds: () => ({ x: 0, y: 0, width: 800, height: 600 }),
    getVisible: () => true,
  });
  const entry = { view };
  const owner = Object.assign(new EventEmitter(), { isDestroyed: () => false });
  const tools = createDesignTools({ reactBridge: () => BRIDGE, ...options });
  const session = tools.start("view-1", entry, {}, { send: () => {}, owner }).session;
  return {
    window,
    webContents,
    ask: (op, args = {}) => tools.handle(entry, { op, session, ...args }),
    stop: () => tools.stop(entry, session),
  };
}

const keyOfHeading = async (t) => JSON.parse((await t.ask("hitTest", { x: 1, y: 1 })).result).key;
// Each lookup marks the element with an attribute of its own (a prefix and the lookup's mark).
const marked = (el) =>
  el.getAttributeNames().some((name) => name.startsWith("data-omnigent-react"));
const marks = (t) => [...t.window.document.querySelectorAll("*")].filter(marked).length;
const NULL = { ok: true, result: "null" };

describe("design tools: React, in the page's own world", () => {
  it("reads React for an element the tools hold, loading the app's bridge once", async () => {
    const t = reactPage();
    const key = await keyOfHeading(t);
    const answer = await t.ask("react", { target: { key } });
    assert.deepEqual(JSON.parse(answer.result), {
      components: ["Heading"],
      source: { file: "src/h1.tsx", line: 3 },
      enclosing: true,
    });
    assert.equal(marks(t), 0, "the element's crossing mark is gone");
    assert.equal(t.window.omnigentReact, undefined, "the bridge isn't in the tools' world");
    await t.ask("react", { target: { key } });
    assert.equal(
      t.webContents.pageCodes.filter((code) => code === BRIDGE).length,
      1,
      "loaded once",
    );
    // React's world never sees the tools' scripts, nor the tools' world React's.
    assert.ok(t.webContents.codes.every((code) => !code.includes("omnigentReact")));
    assert.ok(t.webContents.pageCodes.every((code) => !code.includes("omnigentElementByKey")));
  });

  it("says nothing, and loads nothing, without React or on a production build", async () => {
    for (const options of [{ react: false }, { prod: true }]) {
      const t = reactPage(options);
      // oxlint-disable-next-line no-await-in-loop -- one page at a time
      const key = await keyOfHeading(t);
      // oxlint-disable-next-line no-await-in-loop -- one page at a time
      assert.deepEqual(await t.ask("react", { target: { key } }), NULL);
      assert.ok(!t.webContents.pageCodes.includes(BRIDGE), "no bridge loaded");
      assert.equal(marks(t), 0);
    }
  });

  it("says nothing where the app has no bridge to load", async () => {
    const t = reactPage({ reactBridge: () => null });
    const key = await keyOfHeading(t);
    assert.deepEqual(await t.ask("react", { target: { key } }), NULL);
    assert.equal(marks(t), 0);
  });

  it("bounds a parent pick's DOM hit where it's built, and caps its React part", async () => {
    const t = reactPage();
    const key = await keyOfHeading(t);
    const app = t.window.document.getElementById("app");
    app.setAttribute("aria-label", "y".repeat(70000));
    app.setAttribute("data-testid", "z".repeat(70000));
    const parent = JSON.parse((await t.ask("reactParent", { key })).result);
    assert.ok(parent?.element, "a long aria-label doesn't refuse the parent pick");
    assert.equal(parent.element.ariaLabel.length, 200);
    assert.equal(parent.element.testId.length, 200);
    assert.deepEqual(parent.react.components, ["App"]);
  });

  it("caps a React reply in the page's script, passing on none too large to be real", async () => {
    const huge = BRIDGE.replace(
      'components: [el.id === "app" ? "App" : "Heading"]',
      'components: ["x".repeat(70000)]',
    );
    const t = reactPage({ reactBridge: () => huge });
    const key = await keyOfHeading(t);
    const returned = [];
    const run = t.webContents.executeJavaScript;
    t.webContents.executeJavaScript = async (code) => {
      const answer = await run(code);
      if (typeof answer === "string") returned.push(answer.length);
      return answer;
    };
    assert.deepEqual(await t.ask("react", { target: { key } }), NULL);
    // A parent pick whose React part is oversized gives null too (the page wrote it).
    assert.deepEqual(await t.ask("reactParent", { key }), NULL);
    assert.ok(Math.max(...returned) <= 64 * 1024, "nothing larger than the cap came back");
  });

  it("never lets a page's non-string answer cross to main, whatever its size", async () => {
    const t = reactPage();
    const key = await keyOfHeading(t);
    // A page can replace its own JSON.stringify with something that answers an object.
    vm.runInContext("JSON.stringify = () => ({ big: 'x'.repeat(1e6) });", t.webContents.pageWorld);
    const crossed = [];
    const run = t.webContents.executeJavaScript;
    t.webContents.executeJavaScript = async (code) => {
      const answer = await run(code);
      // The scripts that describe an element (not loading the bridge, or probing for it).
      if (code.includes(".describe(")) crossed.push(answer);
      return answer;
    };
    assert.deepEqual(await t.ask("react", { target: { key } }), NULL);
    assert.deepEqual(await t.ask("reactParent", { key }), NULL);
    assert.deepEqual(crossed, ["null", "null"], "the page's script answered null itself");
  });

  it("passes on a parent pick whose React part is near the cap, with its DOM hit beside it", async () => {
    const near = BRIDGE.replace(
      'components: [el.id === "app" ? "App" : "Heading"]',
      'components: ["x".repeat(65400)]',
    );
    const t = reactPage({ reactBridge: () => near });
    const key = await keyOfHeading(t);
    const answer = (await t.ask("reactParent", { key })).result;
    assert.ok(answer.length > 64 * 1024, "the whole reply is over the React cap");
    assert.equal(JSON.parse(answer).element.tag, "main");
  });

  it("scans nothing to clean up after a parent pick with nothing further out", async () => {
    const t = reactPage();
    const key = await keyOfHeading(t);
    const outer = JSON.parse((await t.ask("reactParent", { key })).result).key;
    // React rendered the outermost element too, so the lookup reaches the page's script.
    vm.runInContext(
      'document.getElementById("app")["__reactFiber$abc"] = { tag: 5, _debugOwner: null };',
      t.webContents.pageWorld,
    );
    const { document } = t.window;
    const scanned = [];
    const querySelectorAll = document.querySelectorAll.bind(document);
    document.querySelectorAll = (selector) => {
      scanned.push(selector);
      return querySelectorAll(selector);
    };
    assert.deepEqual(await t.ask("reactParent", { key: outer }), NULL);
    assert.ok(!scanned.includes("*"), "nothing was marked, so nothing was searched for");
  });

  it("finds a marked element in the document without scanning it for shadow roots", async () => {
    const t = reactPage();
    const key = await keyOfHeading(t);
    const { document } = t.window;
    const scanned = [];
    const querySelectorAll = document.querySelectorAll.bind(document);
    document.querySelectorAll = (selector) => {
      scanned.push(selector);
      return querySelectorAll(selector);
    };
    const answer = await t.ask("react", { target: { key } });
    assert.deepEqual(JSON.parse(answer.result).components, ["Heading"]);
    assert.ok(!scanned.includes("*"), "every element was not visited for a shadow root");
  });

  it("gives no answer to a lookup whose opening ended while the page answered", async () => {
    const NOT_OPEN = { ok: false, error: "the design tool isn't open on this page" };
    for (const op of ["react", "reactParent", "elementRect"]) {
      const t = reactPage();
      // oxlint-disable-next-line no-await-in-loop -- one page at a time
      const key = await keyOfHeading(t);
      const asked = t.ask(op, op === "react" ? { target: { key } } : { key });
      t.stop();
      // oxlint-disable-next-line no-await-in-loop -- one page at a time
      assert.deepEqual(await asked, NOT_OPEN, op);
    }
  });

  it("keeps two lookups on one element from displacing each other", async () => {
    const t = reactPage();
    const key = await keyOfHeading(t);
    // Hovering names it while a click's full lookup is already under way.
    const [brief, full, parent] = await Promise.all([
      t.ask("react", { target: { key }, brief: true }),
      t.ask("react", { target: { key } }),
      t.ask("reactParent", { key }),
    ]);
    assert.deepEqual(JSON.parse(brief.result).components, ["Heading"]);
    assert.deepEqual(JSON.parse(full.result).source, { file: "src/h1.tsx", line: 3 });
    assert.deepEqual(JSON.parse(parent.result).react.components, ["App"]);
    assert.equal(marks(t), 0);
  });

  it("asks only for names, not sources, for a brief lookup (hovering)", async () => {
    const t = reactPage();
    const key = await keyOfHeading(t);
    const answer = await t.ask("react", { target: { key }, brief: true });
    assert.deepEqual(JSON.parse(answer.result), { components: ["Heading"], enclosing: true });
    assert.equal(marks(t), 0);
    // Only `true` is brief; anything else is the full lookup.
    const full = await t.ask("react", { target: { key }, brief: "yes" });
    assert.deepEqual(JSON.parse(full.result).source, { file: "src/h1.tsx", line: 3 });
  });

  it("steps out to the component around an element, as an element the tools hold", async () => {
    const t = reactPage();
    const key = await keyOfHeading(t);
    t.window.document.getElementById("app").getBoundingClientRect = () => ({
      left: 5,
      top: 6,
      width: 70,
      height: 80,
    });
    const up = JSON.parse((await t.ask("reactParent", { key })).result);
    assert.equal(up.element.tag, "main");
    assert.equal(up.element.id, "#app");
    assert.deepEqual(up.rect, { x: 5, y: 6, width: 70, height: 80 });
    assert.deepEqual(up.react.components, ["App"]);
    assert.notEqual(up.key, key);
    assert.equal(marks(t), 0, "both crossing marks are gone");
    // It's found by its key from then on (no point of its own: under the click is the heading).
    const rect = await t.ask("elementRect", { key: up.key });
    assert.deepEqual(JSON.parse(rect.result), { x: 5, y: 6, width: 70, height: 80 });
    // Nothing further out than the outermost component.
    assert.deepEqual(await t.ask("reactParent", { key: up.key }), NULL);
    // An element that's gone has no rect.
    t.window.document.getElementById("app").remove();
    assert.equal((await t.ask("elementRect", { key: up.key })).result, "null");
  });

  it("refuses malformed targets, running nothing", async () => {
    const t = reactPage();
    for (const [op, args] of [
      ["react", { target: { key: "e1'); window.taken = 1; ('" } }],
      ["react", { target: { scope: "s_x", handle: 0 } }],
      ["react", { target: "e1" }],
      ["reactParent", { key: 1 }],
      ["elementRect", { key: "x1" }],
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- one request at a time
      assert.deepEqual(await t.ask(op, args), { ok: false, error: "invalid design tools request" });
    }
    assert.deepEqual(t.webContents.codes, []);
    assert.deepEqual(t.webContents.pageCodes, []);
  });

  it("gives up on a page that never answers, without holding up the tools", async () => {
    const t = reactPage({ opTimeoutMs: 1000, reactTimeoutMs: 60 });
    const key = await keyOfHeading(t);
    t.webContents.pageWorld.hang = true;
    const looking = t.ask("react", { target: { key } });
    // The tools go on meanwhile.
    assert.equal((await t.ask("hitTest", { x: 1, y: 1 })).ok, true);
    assert.deepEqual(await looking, NULL);
    await eventually(() => marks(t) === 0);
  });

  for (const [name, ask] of [
    ["react", (t, key) => t.ask("react", { target: { key } })],
    ["reactParent", (t, key) => t.ask("reactParent", { key })],
  ]) {
    it(`takes off the mark of a marking script that ran only after the ${name} lookup gave up`, async () => {
      const t = reactPage({ opTimeoutMs: 40, reactTimeoutMs: 400 });
      const key = await keyOfHeading(t);
      // The page is busy: its tools-world scripts run in order, but only once it recovers.
      let recover;
      let busy = new Promise((resolve) => {
        recover = resolve;
      });
      const run = t.webContents.executeJavaScriptInIsolatedWorld;
      t.webContents.executeJavaScriptInIsolatedWorld = async (world, scripts) => {
        await busy;
        return run(world, scripts);
      };
      assert.deepEqual(await ask(t, key), NULL);
      assert.equal(marks(t), 0, "nothing ran yet");
      recover();
      busy = Promise.resolve();
      await eventually(() => marks(t) === 0);
      await wait(30);
      assert.equal(marks(t), 0, "the mark that ran late was taken off");
    });
  }
});

describe("design tools: React's page scripts", () => {
  /** A page in one world (the tools' and React's both), and a lookup's two worlds in it. */
  function onePage() {
    const { window } = new JSDOM("<body></body>", { runScripts: "outside-only" });
    const run = async (code) => runInPage(window, code);
    runInPage(window, BRIDGE);
    const keyOf = (el) => {
      window.document.elementFromPoint = () => el;
      return JSON.parse(runInPage(window, hitTestScript(1, 1))).key;
    };
    return { window, keyOf, worlds: { tools: run, page: run, load: async () => true } };
  }
  // React's fiber, as a dev build sets it on the nodes it renders.
  const renderedByReact = (el) => {
    el["__reactFiber$abc"] = { tag: 5, _debugOwner: null };
  };

  it("reads React for an element in an open shadow root, leaving no mark there", async () => {
    const { window, worlds } = onePage();
    const { document } = window;
    const host = document.createElement("x-card");
    document.body.append(host);
    const shadow = host.attachShadow({ mode: "open" });
    const button = document.createElement("button");
    shadow.append(button);
    renderedByReact(button);
    document.elementFromPoint = () => host;
    shadow.elementFromPoint = () => button;
    const { key } = JSON.parse(runInPage(window, hitTestScript(1, 1)));
    const details = JSON.parse(await reactDetails({ key }, worlds));
    assert.deepEqual(details.components, ["Heading"]);
    assert.equal(marked(button), false);
  });

  it("finds an element again by key after its entry was evicted, once it's hit again", () => {
    const { window, keyOf } = onePage();
    const { document } = window;
    const button = document.createElement("button");
    document.body.append(button);
    const key = keyOf(button);
    // Hovering 5,000 other elements pushes the button's entry out.
    const others = Array.from({ length: 5001 }, () => document.createElement("i"));
    document.body.append(...others);
    for (const other of others) keyOf(other);
    assert.equal(runInPage(window, elementRectScript(key)), "null");
    assert.equal(keyOf(button), key);
    assert.notEqual(runInPage(window, elementRectScript(key)), "null");
  });

  it("says nothing for markup outside a React tree, loading nothing", async () => {
    const { window, keyOf, worlds } = onePage();
    const plain = window.document.createElement("p");
    window.document.body.append(plain);
    let loads = 0;
    const load = async () => {
      loads += 1;
      return true;
    };
    assert.equal(await reactDetails({ key: keyOf(plain) }, { ...worlds, load }), "null");
    assert.equal(loads, 0);
    assert.equal(marked(plain), false);
  });
});
