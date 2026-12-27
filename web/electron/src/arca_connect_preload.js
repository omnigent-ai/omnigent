"use strict";

/**
 * Preload for the SHELL-OWNED Arca connect console (arca-connect/index.html).
 * Deliberately narrow: the page can confirm/cancel its own flow and receive
 * init/output/done events — nothing else. It must NOT reuse the main shell
 * preload: this page needs none of those bridges, and consent surfaces should
 * carry the minimum possible capability.
 */

const { contextBridge, ipcRenderer } = require("electron");

/** Subscribe to a main→console channel, passing the payload through. */
function on(channel, callback) {
  ipcRenderer.on(channel, (_event, payload) => {
    if (payload?.appearance) applyAppearance(payload.appearance);
    callback(payload);
  });
}

function applyAppearance(appearance) {
  if (!appearance || typeof appearance !== "object") return;
  const root = document.documentElement;
  if (appearance.colorScheme === "light" || appearance.colorScheme === "dark") {
    root.style.colorScheme = appearance.colorScheme;
  }
  const properties = {
    "--background": "color",
    "--card-solid": "color",
    "--popover": "color",
    "--popover-foreground": "color",
    "--muted": "color",
    "--muted-foreground": "color",
    "--foreground-tertiary": "color",
    "--secondary": "color",
    "--border": "color",
    "--menu-surface-border": "color",
    "--primary-cta": "color",
    "--primary-cta-foreground": "color",
    "--ring": "color",
    "--brand-accent": "color",
    "--success": "color",
    "--danger": "color",
    "--text-ui": "font-size",
    "--text-sm": "font-size",
    "--ui-font-family": "font-family",
  };
  for (const [name, property] of Object.entries(properties)) {
    const value = appearance.tokens?.[name];
    if (typeof value !== "string" || value.length > 256) continue;
    const resolved =
      property === "color" && !CSS.supports(property, value) ? `hsl(${value})` : value;
    if (CSS.supports(property, resolved)) {
      root.style.setProperty(name, resolved);
    }
  }
}

contextBridge.exposeInMainWorld("arcaConnect", {
  /** The user confirmed — run the command. Accepted only from this window. */
  confirm: () => ipcRenderer.send("arca-connect:confirm"),
  /** Cancel / close the console (kills a mid-run command). */
  cancel: () => ipcRenderer.send("arca-connect:cancel"),
  /** Resize the shell-owned window to the rendered page, within main-owned bounds. */
  resizeToContent: (size) => ipcRenderer.send("arca-connect:resize", size),
  /** `{ serverUrl, command }` once the flow is ready. */
  onInit: (callback) => on("arca-connect:init", callback),
  /** `{ login, command }` when a command was spawned. */
  onStarted: (callback) => on("arca-connect:started", callback),
  /** A chunk of live stdout/stderr. */
  onOutput: (callback) => on("arca-connect:output", callback),
  /** `{ ok, error }` once the connect, and any sign-in it needed, finishes. */
  onDone: (callback) => on("arca-connect:done", callback),
});
