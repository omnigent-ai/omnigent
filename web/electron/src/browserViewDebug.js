"use strict";

function debugBrowserView(action, details) {
  if (process.env.OMNIGENT_DEBUG_BROWSER_VIEW !== "1") return;
  console.debug("[browser-view]", JSON.stringify({ time: Date.now(), action, ...details }));
}

function traceBrowserViewIpc(method, args) {
  if (process.env.OMNIGENT_DEBUG_BROWSER_VIEW !== "1") return undefined;
  const received = Date.now();
  const started = performance.now();
  debugBrowserView("ipc-received", { method, args, received });
  return () =>
    debugBrowserView("ipc-handled", {
      method,
      received,
      durationMs: performance.now() - started,
    });
}

function startBrowserViewLagMonitor() {
  if (process.env.OMNIGENT_DEBUG_BROWSER_VIEW !== "1") return;
  let previous = performance.now();
  const timer = setInterval(() => {
    const now = performance.now();
    const driftMs = now - previous - 50;
    previous = now;
    if (driftMs > 100) debugBrowserView("event-loop-lag", { driftMs });
  }, 50);
  timer.unref();
}

module.exports = { debugBrowserView, traceBrowserViewIpc, startBrowserViewLagMonitor };
