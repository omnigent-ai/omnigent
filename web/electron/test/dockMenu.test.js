const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const { dockMenuTemplate, installDockMenu } = require("../src/dockMenu");

/** A fake Menu whose built menu is the template itself, and an app with an optional Dock. */
function harness({ withDock }) {
  const calls = { setMenu: [], newWindow: 0 };
  const Menu = { buildFromTemplate: (template) => ({ items: template }) };
  const app = withDock ? { dock: { setMenu: (menu) => calls.setMenu.push(menu) } } : {};
  const newWindow = () => {
    calls.newWindow += 1;
  };
  return { app, Menu, newWindow, calls };
}

describe("dockMenuTemplate", () => {
  it("offers a single New Window item that opens a window", () => {
    let opened = 0;
    const template = dockMenuTemplate({
      newWindow: () => {
        opened += 1;
      },
    });
    assert.deepEqual(
      template.map(({ id, label }) => ({ id, label })),
      [{ id: "dock_new_window", label: "New Window" }],
    );
    // Electron passes (menuItem, window, event); the action takes none of them.
    template[0].click({}, undefined, {});
    assert.equal(opened, 1);
  });
});

describe("installDockMenu", () => {
  it("sets the Dock menu when the app has a Dock", () => {
    const { app, Menu, newWindow, calls } = harness({ withDock: true });
    const menu = installDockMenu({ app, Menu, newWindow });
    assert.deepEqual(calls.setMenu, [menu]);
    menu.items[0].click();
    assert.equal(calls.newWindow, 1);
  });

  it("does nothing without a Dock (Windows and Linux)", () => {
    const { app, Menu, newWindow, calls } = harness({ withDock: false });
    assert.equal(installDockMenu({ app, Menu, newWindow }), null);
    assert.deepEqual(calls.setMenu, []);
  });
});
