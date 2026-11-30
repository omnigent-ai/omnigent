const { it } = require("node:test");
const assert = require("node:assert/strict");
const {
  debugBrowserView,
  traceBrowserViewIpc,
  startBrowserViewLagMonitor,
} = require("../src/browserViewDebug");

it("leaves diagnostics inert by default and records IPC and event-loop lag when enabled", (t) => {
  const previous = process.env.OMNIGENT_DEBUG_BROWSER_VIEW;
  t.after(() => {
    if (previous === undefined) delete process.env.OMNIGENT_DEBUG_BROWSER_VIEW;
    else process.env.OMNIGENT_DEBUG_BROWSER_VIEW = previous;
  });
  delete process.env.OMNIGENT_DEBUG_BROWSER_VIEW;
  const records = [];
  t.mock.method(console, "debug", (_label, json) => records.push(JSON.parse(json)));
  let tick;
  let interval;
  t.mock.method(global, "setInterval", (callback, delay) => {
    tick = callback;
    interval = delay;
    return { unref() {} };
  });
  let now = 1000;
  t.mock.method(performance, "now", () => now);
  debugBrowserView("attach", {});
  assert.equal(traceBrowserViewIpc("browser-set-active", { conversationId: null }), undefined);
  startBrowserViewLagMonitor();
  assert.deepEqual(records, []);
  assert.equal(tick, undefined);

  process.env.OMNIGENT_DEBUG_BROWSER_VIEW = "1";
  const finish = traceBrowserViewIpc("browser-set-active", { conversationId: null });
  now += 20;
  finish();
  assert.equal(records[1].durationMs, 20);
  startBrowserViewLagMonitor();
  assert.equal(interval, 50);
  now += 200;
  tick();
  assert.deepEqual(
    records.map((record) => record.action),
    ["ipc-received", "ipc-handled", "event-loop-lag"],
  );
  assert.equal(records[2].driftMs, 150);
  assert.ok(records.every((record) => typeof record.time === "number"));
});
