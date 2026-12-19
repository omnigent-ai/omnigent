"use strict";

// One agent step's guard on Mac Chrome: its grant, its deadline and its window. Every
// DevTools command the step sends is checked against it just before it goes out
// (macChromeCdp.js), so a step stops at its next side effect wherever it was waiting:
// a DNS lookup, a tab's attach, the user's localhost dialog.

const { AsyncLocalStorage } = require("node:async_hooks");

const steps = new AsyncLocalStorage();

// Commands that only read, or that hold the page to the policy: they may go out under a step
// whose guard failed. Everything else a step sends is a side effect, and is checked.
const UNCHECKED_METHODS = new Set([
  // Reads.
  "Browser.getVersion",
  "Page.getFrameTree",
  "Page.getLayoutMetrics",
  "Page.getNavigationHistory",
  "Target.getTargetInfo",
  "Target.getTargets",
  // Attaching and detaching, and the hold itself (macChromeWatch.js).
  "Target.attachToTarget",
  "Target.detachFromTarget",
  "Target.setAutoAttach",
  "Target.setDiscoverTargets",
  "Page.enable",
  "Runtime.enable",
  "Fetch.enable",
  "Fetch.continueRequest",
  "Fetch.failRequest",
  "Network.enable",
  "Network.setBypassServiceWorker",
  "Network.setCacheDisabled",
  "Browser.setDownloadBehavior",
  // What the agent's own guard does to a page: dismiss its dialog, stop its workers.
  "Page.handleJavaScriptDialog",
  "ServiceWorker.enable",
  "ServiceWorker.stopAllWorkers",
  "ServiceWorker.stopWorker",
]);

class StepRefusal extends Error {}

/** Run `fn` as one step: `refusal()` says why its next side effect may not go out, or null. */
function runStep(refusal, fn) {
  return steps.run({ refusal }, fn);
}

/** Run `fn` outside any step, for work a step only set off (a viewer following its tab). */
function outsideStep(fn) {
  return steps.exit(fn);
}

/** Why the current step may not send `method` now, or null (outside a step, always null). */
function stepRefusal(method) {
  const step = steps.getStore();
  if (!step || UNCHECKED_METHODS.has(method)) return null;
  return step.refusal();
}

module.exports = { StepRefusal, UNCHECKED_METHODS, outsideStep, runStep, stepRefusal };
