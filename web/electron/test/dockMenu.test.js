// Guards that the Dock menu is only installed where Electron provides a Dock (macOS).

const { it } = require("node:test");
const assert = require("node:assert/strict");

const { installDockMenu } = require("../src/dockMenu");

it("installs no Dock menu without a Dock (Windows and Linux)", () => {
  let built = 0;
  const Menu = {
    buildFromTemplate: () => {
      built += 1;
      return {};
    },
  };
  assert.equal(installDockMenu({ app: {}, Menu, newWindow: () => {} }), null);
  assert.equal(built, 0);
});
