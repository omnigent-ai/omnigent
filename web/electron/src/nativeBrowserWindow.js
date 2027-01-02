// The preview is a user-owned AppKit surface. Only the main process loads the addon.
const path = require("node:path");
const fs = require("node:fs");

const output = path.join(__dirname, "../native/owl/.build");
const host = path.join(output, "host/Build/Products/Debug/Omnigent Web Host.app");

function nativeBrowserPreviewEnabled({ packaged, platform, systemVersion, requested }) {
  return (
    !packaged && platform === "darwin" && Number.parseInt(systemVersion, 10) >= 26 && requested
  );
}

function paneResources(packaged, resourcesPath) {
  const directory = packaged ? path.join(resourcesPath, "owl-browser") : output;
  return {
    addonPath: path.join(directory, "omnigent_browser.node"),
    hostPath: packaged ? path.join(directory, "Omnigent Web Host.app") : host,
  };
}

function nativeBrowserTabsEnabled({ platform, systemVersion, requested, resources }) {
  return (
    !!requested &&
    platform === "darwin" &&
    Number.parseInt(systemVersion, 10) >= 26 &&
    fs.existsSync(resources.addonPath) &&
    fs.existsSync(resources.hostPath)
  );
}

const previewWindows = new Set();

function currentBrowserPage(registry) {
  const entry = registry?.get(registry.activeConversationId());
  if (!entry || entry.agentContext || entry.view.webContents.isDestroyed()) return "";
  const url = URL.parse(entry.view.webContents.getURL());
  return url && ["https:", "http:"].includes(url.protocol) && !url.username && !url.password
    ? url.href
    : "";
}

function openNativeBrowserWindow({ BrowserWindow, dialog, initialUrl = "", loadAddon = require }) {
  let win;
  try {
    const browser = loadAddon(path.join(output, "omnigent_browser.node"));
    win = new BrowserWindow({
      width: 960,
      height: 680,
      title: "Omnigent Native Browser",
      show: false,
      webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false },
    });
    browser.mount(win.getNativeWindowHandle(), host, initialUrl);
    previewWindows.add(win);
    win.once("closed", () => previewWindows.delete(win));
    win.show();
    return win;
  } catch (error) {
    if (win && !win.isDestroyed()) win.destroy();
    dialog.showErrorBox("Could not open the native browser", error.message);
    return null;
  }
}

module.exports = {
  paneResources,
  nativeBrowserTabsEnabled,
  currentBrowserPage,
  nativeBrowserPreviewEnabled,
  openNativeBrowserWindow,
};
