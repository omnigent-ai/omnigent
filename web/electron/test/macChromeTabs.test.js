// Tests for src/macChromeTabs.js, run with `node --test`: per-session tab
// ownership of one Mac Chrome, against an in-process fake DevTools endpoint.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const { CdpConnection } = require("../src/macChromeCdp");
const { MacChromeTabs } = require("../src/macChromeTabs");
const { FakeCdpBrowser } = require("./fixtures/fakeCdpBrowser");

const tick = () =>
  new Promise((resolve) => {
    setImmediate(resolve);
  });

async function setup() {
  const browser = new FakeCdpBrowser();
  const connection = new CdpConnection(browser.transport());
  const tabs = new MacChromeTabs(connection);
  await tabs.start();
  return { browser, connection, tabs };
}

describe("macChromeTabs — ownership", () => {
  it("gives Chrome's start tab to the first session and a new tab to the next", async () => {
    const { browser, tabs } = await setup();
    const [start] = browser.targets.keys();
    assert.equal(await tabs.ensureSessionTab("A"), start);
    assert.equal(await tabs.ensureSessionTab("A"), start, "a session keeps its tab");
    const second = await tabs.ensureSessionTab("B");
    assert.notEqual(second, start);
    assert.deepEqual(
      tabs.sessionTabs("B").map((tab) => tab.targetId),
      [second],
    );
    assert.equal(tabs.ownerOf(start), "A");
  });

  it("never gives two sessions asking at once the same tab", async () => {
    const { tabs } = await setup();
    const [a, b, c] = await Promise.all(["A", "B", "C"].map((s) => tabs.ensureSessionTab(s)));
    assert.equal(new Set([a, b, c]).size, 3);
  });

  it("gives a pop-up to the session whose tab opened it", async () => {
    const { browser, tabs } = await setup();
    const opener = await tabs.ensureSessionTab("A");
    await tabs.ensureSessionTab("B");
    const changed = [];
    tabs.on("changed", (sessionId) => changed.push(sessionId));
    const popup = browser.openPopup(opener, "https://example.com/");
    await tick();
    assert.equal(tabs.ownerOf(popup.targetId), "A");
    const listed = tabs.sessionTabs("A").find((tab) => tab.targetId === popup.targetId);
    assert.equal(listed.openedByPage, true);
    assert.equal(listed.url, "https://example.com/");
    assert.ok(changed.includes("A"));
    assert.equal(
      tabs.sessionTabs("B").some((tab) => tab.targetId === popup.targetId),
      false,
    );
  });

  it("adopts a tab no session owns before opening a new one", async () => {
    const { browser, tabs } = await setup();
    await tabs.ensureSessionTab("A");
    const stray = browser.addPage("https://stray.example/");
    await tick();
    assert.equal(await tabs.ensureSessionTab("B"), stray.targetId);
  });
});

describe("macChromeTabs — tabs a session opens, closes and shows", () => {
  it("closes only the session's own tabs", async () => {
    const { browser, tabs } = await setup();
    const own = await tabs.ensureSessionTab("A");
    const other = await tabs.ensureSessionTab("B");
    await assert.rejects(tabs.closeTab("A", other), /belongs to another session/);
    assert.ok(browser.targets.has(other));
    const extra = await tabs.openTab("A");
    await tabs.closeTab("A", extra);
    assert.equal(browser.targets.has(extra), false);
    assert.deepEqual(
      tabs.sessionTabs("A").map((tab) => tab.targetId),
      [own],
    );
  });

  it("tells listeners when the shown tab changes, and only then", async () => {
    const { tabs } = await setup();
    const first = await tabs.ensureSessionTab("A");
    const second = await tabs.openTab("A");
    const changed = [];
    tabs.on("changed", (sessionId) => changed.push(sessionId));
    tabs.setShownTab("A", second);
    tabs.setShownTab("A", second);
    tabs.setShownTab("A", first);
    assert.deepEqual(changed, ["A", "A"]);
  });

  it("acts in the shown tab, else the one used last, else the first", async () => {
    const { tabs } = await setup();
    const first = await tabs.ensureSessionTab("A");
    const second = await tabs.openTab("A");
    const third = await tabs.openTab("A");
    const elsewhere = await tabs.ensureSessionTab("B");
    assert.equal(await tabs.agentTab("A"), first);
    tabs.markUsed("A", second);
    assert.equal(await tabs.agentTab("A"), second);
    assert.equal(tabs.setShownTab("A", elsewhere), false, "another session's tab can't be shown");
    assert.equal(tabs.setShownTab("A", third), true);
    assert.equal(await tabs.agentTab("A"), third);
  });

  it("forgets a tab Chrome closed, and falls back to another of the session's", async () => {
    const { browser, connection, tabs } = await setup();
    const first = await tabs.ensureSessionTab("A");
    const second = await tabs.openTab("A");
    tabs.setShownTab("A", second);
    await connection.send("Target.closeTarget", { targetId: second });
    await tick();
    assert.equal(tabs.ownerOf(second), null);
    assert.equal(await tabs.agentTab("A"), first);
    assert.equal(browser.targets.has(second), false);
  });

  it("tries discovery again after a failure on the same connection", async () => {
    const browser = new FakeCdpBrowser();
    browser.failOnce.add("Target.getTargets");
    const connection = new CdpConnection(browser.transport());
    const tabs = new MacChromeTabs(connection);
    await assert.rejects(tabs.start(), /getTargets failed/);
    await tabs.start();
    const [start] = browser.targets.keys();
    assert.equal(await tabs.ensureSessionTab("A"), start);
  });

  it("resets every session when Chrome's connection closes", async () => {
    const { browser, tabs } = await setup();
    await tabs.ensureSessionTab("A");
    await tabs.ensureSessionTab("B");
    const reset = new Promise((resolve) => {
      tabs.once("reset", resolve);
    });
    browser.close();
    assert.deepEqual((await reset).sort(), ["A", "B"]);
    assert.deepEqual(tabs.sessionTabs("A"), []);
    await assert.rejects(tabs.ensureSessionTab("A"), /closed/);
  });
});
