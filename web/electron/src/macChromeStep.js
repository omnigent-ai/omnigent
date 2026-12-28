"use strict";

// One agent step's guard on Mac Chrome: its grant, its deadline and its window. Every
// DevTools command the step sends is checked against it just before it goes out
// (macChromeCdp.js), so a step stops at its next side effect wherever it was waiting:
// a DNS lookup, a tab's attach.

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
  "Browser.setPermission",
  // What the agent's own guard does to a page: dismiss its dialog, stop its workers.
  "Page.handleJavaScriptDialog",
  "ServiceWorker.enable",
  "ServiceWorker.stopAllWorkers",
  "ServiceWorker.stopWorker",
  // Letting go of the step's own handles in the page.
  "Runtime.releaseObjectGroup",
]);

class StepRefusal extends Error {}

/** Run `fn` as one step: `refusal()` says why its next side effect may not go out, or null. */
function runStep(refusal, fn) {
  return steps.run({ refusal, held: new Set() }, fn);
}

// What a command of the step starts holding on the page (a key or button down, an
// interception on), and what one lets go of. A release still goes out once the step may not
// act, but only of what this step itself pressed or turned on: a revoke mid-input mustn't
// leave a key or button down, or the page intercepting.
function holdStartedBy(method, params) {
  const type = params?.type;
  if (method === "Input.dispatchKeyEvent" && (type === "keyDown" || type === "rawKeyDown")) {
    return `key:${params.code || params.key}`;
  }
  if (method === "Input.dispatchMouseEvent" && type === "mousePressed" && params?.button) {
    return `mouse:${params.button}`;
  }
  if (method === "Input.setInterceptDrags" && params?.enabled === true) return "drags";
  if (method === "Page.setInterceptFileChooserDialog" && params?.enabled === true) {
    return "file-chooser";
  }
  return null;
}

// `retires`: once Chrome takes it, the hold is over. A drag's cancel doesn't end its
// interception, which is turned off after.
function holdEndedBy(method, params) {
  const type = params?.type;
  if (method === "Input.dispatchKeyEvent" && type === "keyUp") {
    return { hold: `key:${params.code || params.key}`, retires: true };
  }
  if (method === "Input.dispatchMouseEvent" && type === "mouseReleased" && params?.button) {
    return { hold: `mouse:${params.button}`, retires: true };
  }
  // A drag the page started with interception on ends by cancelling it, never by dropping.
  if (method === "Input.dispatchDragEvent" && type === "dragCancel") {
    return { hold: "drags", retires: false };
  }
  if (method === "Input.setInterceptDrags" && params?.enabled === false) {
    return { hold: "drags", retires: true };
  }
  if (method === "Page.setInterceptFileChooserDialog" && params?.enabled === false) {
    return { hold: "file-chooser", retires: true };
  }
  return null;
}

/** Run `fn` outside any step, for work a step only set off (a viewer following its tab). */
function outsideStep(fn) {
  return steps.exit(fn);
}

/** Why the current step may not send `method` now, or null (outside a step, always null). */
function stepRefusal(method, params) {
  const step = steps.getStore();
  if (!step || UNCHECKED_METHODS.has(method)) return null;
  const released = holdEndedBy(method, params);
  if (released && step.held.has(released.hold)) return null;
  const refused = step.refusal();
  const held = refused ? null : holdStartedBy(method, params);
  if (held) step.held.add(held);
  return refused;
}

/**
 * What to do once Chrome takes `method`, for the step sending it (its reply comes outside the
 * step): a release it took ends its hold, so a later release of the same key or button (after
 * a press the guard refused) is no longer the step's to send. One that fails leaves the hold,
 * for the cleanup to release again.
 */
function stepTaken(method, params) {
  const step = steps.getStore();
  const released = step ? holdEndedBy(method, params) : null;
  return released?.retires ? () => step.held.delete(released.hold) : null;
}

module.exports = {
  StepRefusal,
  UNCHECKED_METHODS,
  outsideStep,
  runStep,
  stepRefusal,
  stepTaken,
};
