// Preloaded before main.js: records shell.openExternal calls without launching
// anything, and the native message boxes the app shows.
"use strict";

const { dialog, shell } = require("electron");

globalThis.externalHandoffs = { openExternal: [], messageBoxes: [] };

shell.openExternal = async (url) => {
  globalThis.externalHandoffs.openExternal.push(url);
};

for (const name of ["showMessageBox", "showMessageBoxSync"]) {
  const original = dialog[name].bind(dialog);
  dialog[name] = (...args) => {
    const options = args.find((arg) => arg && typeof arg === "object" && "message" in arg);
    globalThis.externalHandoffs.messageBoxes.push(`${options?.message}\n${options?.detail ?? ""}`);
    return original(...args);
  };
}
