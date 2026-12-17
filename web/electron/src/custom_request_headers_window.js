// Shell-owned editor for the Debug menu's custom request headers, with guarded IPC.

"use strict";

const { pathToFileURL } = require("node:url");

const { validateCustomRequestHeaders } = require("./custom_request_headers");

const EDITOR_WIDTH = 640;
const EDITOR_HEIGHT = 440;

/**
 * @param {object} deps
 * @param {typeof import("electron").BrowserWindow} deps.BrowserWindow
 * @param {import("electron").IpcMain} deps.ipcMain
 * @param {import("electron").NativeTheme} deps.nativeTheme
 * @param {() => { name: string, value: string }[]} deps.getHeaders The saved headers.
 * @param {(headers: { name: string, value: string }[]) => void} deps.saveHeaders
 *   Persist a validated list (empty clears it).
 * @param {() => boolean} deps.isEnabled Whether the Debug menu is enabled; the
 *   editor neither opens nor saves without it.
 * @param {string} deps.editorPage Absolute path to the bundled editor HTML.
 * @param {string} deps.preloadPath Absolute path to custom_request_headers_preload.js.
 * @param {NodeJS.Platform} [deps.platform]
 */
function createCustomRequestHeadersWindow({
  BrowserWindow,
  ipcMain,
  nativeTheme,
  getHeaders,
  saveHeaders,
  isEnabled,
  editorPage,
  preloadPath,
  platform = process.platform,
}) {
  const editorPageUrl = pathToFileURL(editorPage);
  /** @type {Electron.BrowserWindow | null} */
  let editor = null;
  /** @type {Electron.BrowserWindow | null} */
  let parent = null;

  function senderIsEditor(event) {
    if (!editor || editor.isDestroyed() || event.sender !== editor.webContents) return false;
    const frameUrl = event.senderFrame?.url ?? event.sender?.getURL?.() ?? "";
    try {
      const url = new URL(frameUrl);
      return url.protocol === "file:" && url.pathname === editorPageUrl.pathname;
    } catch {
      return false;
    }
  }

  function guard(event) {
    if (!senderIsEditor(event) || !isEnabled()) {
      throw new Error("Custom request headers can only be changed from their own window");
    }
  }

  function closeEditor() {
    if (editor && !editor.isDestroyed()) editor.close();
  }

  function open(nextParent = null) {
    if (!isEnabled()) return null;
    const validParent = nextParent && !nextParent.isDestroyed() ? nextParent : null;
    if (editor && !editor.isDestroyed()) {
      if (parent === validParent) {
        if (editor.isMinimized()) editor.restore();
        editor.show();
        editor.focus();
        return editor;
      }
      editor.destroy();
    }

    parent = validParent;
    editor = new BrowserWindow({
      ...(parent ? { parent } : {}),
      modal: Boolean(parent),
      title: "Custom Request Headers",
      width: EDITOR_WIDTH,
      height: EDITOR_HEIGHT,
      minWidth: 520,
      minHeight: 340,
      resizable: true,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      skipTaskbar: true,
      show: false,
      backgroundColor: nativeTheme.shouldUseDarkColors ? "#151515" : "#ffffff",
      webPreferences: {
        preload: preloadPath,
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    });
    if (platform === "darwin") editor.excludedFromShownWindowsMenu = true;

    editor.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
    editor.webContents.on("will-navigate", (event, targetUrl) => {
      if (targetUrl !== editorPageUrl.href) event.preventDefault();
    });

    const opened = editor;
    const openedParent = parent;
    const onParentClosed = () => {
      if (!opened.isDestroyed()) opened.destroy();
    };
    openedParent?.on("closed", onParentClosed);
    opened.once("ready-to-show", () => {
      if (!opened.isDestroyed()) opened.show();
    });
    opened.on("closed", () => {
      if (openedParent && !openedParent.isDestroyed()) {
        openedParent.removeListener("closed", onParentClosed);
      }
      if (editor === opened) {
        editor = null;
        parent = null;
      }
    });
    void opened.loadFile(editorPage);
    return opened;
  }

  function registerIpc() {
    ipcMain.handle("omnigent:custom-request-headers-get", (event) => {
      guard(event);
      return getHeaders();
    });

    ipcMain.handle("omnigent:custom-request-headers-save", (event, headers) => {
      guard(event);
      const result = validateCustomRequestHeaders(headers);
      if (!result.ok) return result;
      saveHeaders(result.headers);
      return result;
    });

    ipcMain.on("omnigent:custom-request-headers-close", (event) => {
      if (senderIsEditor(event)) closeEditor();
    });
  }

  return { open, close: closeEditor, registerIpc };
}

module.exports = { createCustomRequestHeadersWindow, EDITOR_WIDTH, EDITOR_HEIGHT };
