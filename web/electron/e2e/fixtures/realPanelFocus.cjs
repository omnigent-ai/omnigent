// Preloaded before main.js: the floating panel's page sees its real focus. Playwright emulates
// focus on every page it drives, so a hidden panel would otherwise report document.hasFocus().
"use strict";

const { app } = require("electron");

const PANEL_PATH = "/compose/floating";

app.on("web-contents-created", (_event, contents) => {
  contents.on("did-start-navigation", (details) => {
    if (!URL.canParse(details.url) || new URL(details.url).pathname !== PANEL_PATH) return;
    // Before the page's scripts run, and after Playwright's own session turned emulation on.
    if (!contents.debugger.isAttached()) contents.debugger.attach("1.3");
    contents.debugger
      .sendCommand("Emulation.setFocusEmulationEnabled", { enabled: false })
      .catch(() => {});
  });
});
