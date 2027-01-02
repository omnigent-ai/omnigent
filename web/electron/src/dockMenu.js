"use strict";

// The menu macOS shows when the user right-clicks the app's Dock icon. macOS adds the
// open windows, Options, Show All Windows, Hide and Quit around these items itself.

/**
 * @param {{ newWindow: () => void }} actions
 * @returns {Electron.MenuItemConstructorOptions[]}
 */
function dockMenuTemplate({ newWindow }) {
  return [{ id: "dock_new_window", label: "New Window", click: () => newWindow() }];
}

/**
 * Set the Dock menu. Electron only exposes `app.dock` on macOS, so this does nothing elsewhere.
 *
 * @param {{ app: Electron.App, Menu: typeof Electron.Menu, newWindow: () => void }} deps
 * @returns {Electron.Menu | null} The installed menu, or null without a Dock.
 */
function installDockMenu({ app, Menu, newWindow }) {
  if (!app.dock) return null;
  const menu = Menu.buildFromTemplate(dockMenuTemplate({ newWindow }));
  app.dock.setMenu(menu);
  return menu;
}

module.exports = { dockMenuTemplate, installDockMenu };
