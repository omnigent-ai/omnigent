// Preloaded before main.js: reports macOS, so the shell builds the floating New Agent panel
// (macOS-only) on any desktop, and keeps each global shortcut's press handler for the test.
"use strict";

Object.defineProperty(process, "platform", { value: "darwin" });

const { globalShortcut } = require("electron");

/** Each registered accelerator's press handler, as main.js passed it. */
global.omnigentTestShortcutPresses = new Map();
const register = globalShortcut.register.bind(globalShortcut);
globalShortcut.register = (accelerator, press) => {
  global.omnigentTestShortcutPresses.set(accelerator, press);
  try {
    register(accelerator, press);
  } catch {
    // A headless display may refuse the chord; the test presses it through the handler.
  }
  return true;
};
