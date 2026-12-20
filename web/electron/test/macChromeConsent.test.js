// Tests for src/macChromeConsent.js, run with `node --test`: the per-session
// consent for an agent to use the desktop's Mac Chrome.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const { createMacChromeConsent, macChromeConsentDialog } = require("../src/macChromeConsent");

const SERVER = "https://omnigent.example.com";

function setup(answers = [], { now } = {}) {
  const file = path.join(
    fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-consent-")),
    "consent.json",
  );
  const shown = [];
  const consent = createMacChromeConsent({
    file,
    showDialog: async (options) => {
      shown.push(options);
      return answers.shift();
    },
    now,
  });
  return { consent, file, shown };
}

describe("macChromeConsent", () => {
  it("asks once per session and remembers the answer on this device", async () => {
    const { consent, file, shown } = setup([true, false]);
    assert.equal(consent.get(SERVER, "s1"), undefined);
    assert.equal(await consent.ask(SERVER, "s1", { sessionTitle: "Fix the build" }), true);
    assert.equal(await consent.ask(SERVER, "s1"), true);
    assert.equal(shown.length, 1);
    assert.equal(shown[0].sessionTitle, "Fix the build");
    assert.equal(await consent.ask(SERVER, "s2"), false);
    assert.equal(shown.length, 2);
    const reread = createMacChromeConsent({ file, showDialog: () => assert.fail("asked again") });
    assert.equal(reread.get(SERVER, "s1"), true);
    assert.equal(reread.get(SERVER, "s2"), false);
    assert.equal(reread.get("https://other.example.com", "s1"), undefined, "per server");
    assert.equal(fs.statSync(file).mode & 0o777, 0o600);
  });

  it("shows one dialog for asks that overlap, as every window hears the action", async () => {
    let release;
    const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-consent-")), "c.json");
    let shown = 0;
    const consent = createMacChromeConsent({
      file,
      showDialog: () => {
        shown += 1;
        return new Promise((resolve) => {
          release = resolve;
        });
      },
    });
    const asks = [consent.ask(SERVER, "s1"), consent.ask(SERVER, "s1"), consent.ask(SERVER, "s1")];
    await new Promise((resolve) => {
      setImmediate(resolve);
    });
    release(true);
    assert.deepEqual(await Promise.all(asks), [true, true, true]);
    assert.equal(shown, 1);
  });

  it("is revocable, and asks again before the session's next action", async () => {
    const { consent, shown } = setup([true, false]);
    await consent.ask(SERVER, "s1");
    consent.revoke(SERVER, "s1");
    assert.equal(consent.get(SERVER, "s1"), undefined);
    assert.equal(await consent.ask(SERVER, "s1"), false);
    assert.equal(shown.length, 2);
    assert.equal(typeof consent.set, "undefined", "nothing but the dialog allows");
  });

  it("remembers nothing when the dialog gives no answer, and reads a corrupt file as unasked", async () => {
    const { consent, file } = setup([undefined]);
    assert.equal(await consent.ask(SERVER, "s1"), false);
    assert.equal(consent.get(SERVER, "s1"), undefined);
    // A store opened on a corrupt file, as at the next launch: nothing decided yet.
    fs.writeFileSync(file, "{not json");
    const reopened = createMacChromeConsent({ file, showDialog: async () => true });
    assert.equal(reopened.get(SERVER, "s1"), undefined);
    assert.equal(await reopened.ask(SERVER, "s1"), true, "it asks, and saves the answer");
    assert.equal(
      createMacChromeConsent({ file, showDialog: async () => false }).get(SERVER, "s1"),
      true,
    );
  });

  it("defaults the native dialog to Don't Allow", async () => {
    const calls = [];
    const dialog = {
      showMessageBox: async (...args) => {
        calls.push(args);
        return { response: 1 };
      },
    };
    assert.equal(
      await macChromeConsentDialog(dialog)({ server: SERVER, sessionId: "s1", sessionTitle: "T" }),
      false,
    );
    const options = calls[0].at(-1);
    assert.deepEqual(options.buttons, ["Allow", "Don't Allow"]);
    assert.equal(options.defaultId, 1);
    assert.equal(options.cancelId, 1);
    assert.match(options.detail, /"T" \(session s1\) on https:\/\/omnigent\.example\.com/);
  });

  it("brings a hidden or minimized window to the front, and bounces the Dock until answered", async () => {
    const events = [];
    const window = {
      isDestroyed: () => false,
      isMinimized: () => true,
      restore: () => events.push("restore"),
      show: () => events.push("show"),
      focus: () => events.push("focus"),
    };
    const app = {
      focus: (options) => events.push(`app.focus ${JSON.stringify(options)}`),
      dock: {
        bounce: (type) => {
          events.push(`bounce ${type}`);
          return 7;
        },
        cancelBounce: (id) => events.push(`cancelBounce ${id}`),
      },
    };
    const dialog = {
      showMessageBox: async (parent) => {
        events.push(parent === window ? "sheet on the window" : "dialog");
        return { response: 0 };
      },
    };
    const allowed = await macChromeConsentDialog(dialog, { app })({
      window,
      server: SERVER,
      sessionId: "s1",
    });
    assert.equal(allowed, true);
    assert.deepEqual(events, [
      "restore",
      "show",
      "focus",
      'app.focus {"steal":true}',
      "bounce critical",
      "sheet on the window",
      "cancelBounce 7",
    ]);
    // Without a window, the app still comes forward for its own dialog.
    events.length = 0;
    await macChromeConsentDialog(dialog, { app })({ server: SERVER, sessionId: "s2" });
    assert.deepEqual(events, [
      'app.focus {"steal":true}',
      "bounce critical",
      "dialog",
      "cancelBounce 7",
    ]);
  });

  it("lets a revoke made while the dialog is open win over its Allow", async () => {
    let answer;
    const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-consent-")), "c.json");
    const consent = createMacChromeConsent({
      file,
      showDialog: () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    });
    const asking = consent.ask(SERVER, "s1");
    await new Promise((resolve) => {
      setImmediate(resolve);
    });
    consent.revoke(SERVER, "s1");
    answer(true);
    assert.equal(await asking, false);
    assert.equal(consent.get(SERVER, "s1"), undefined);
  });

  it("asks again after a no when the user wants to change it, but not in a storm", async () => {
    let clock = Date.parse("2026-01-01T00:00:00Z");
    const { consent, shown } = setup([false, true], { now: () => clock });
    assert.equal(await consent.ask(SERVER, "s1"), false);
    assert.equal(await consent.ask(SERVER, "s1"), false, "not re-asked on its own");
    assert.equal(await consent.ask(SERVER, "s1", { again: true }), false, "too soon");
    assert.equal(shown.length, 1);
    clock += 31 * 1000;
    assert.equal(await consent.ask(SERVER, "s1", { again: true }), true);
    assert.equal(shown.length, 2);
    assert.equal(consent.get(SERVER, "s1"), true);
  });

  it("shows a server's dialogs one at a time, each naming its session", async () => {
    const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-consent-")), "c.json");
    const open = [];
    const consent = createMacChromeConsent({
      file,
      showDialog: (options) =>
        new Promise((resolve) => {
          open.push({ ...options, resolve });
        }),
    });
    const first = consent.ask(SERVER, "s1");
    const second = consent.ask(SERVER, "s2");
    const tick = () =>
      new Promise((resolve) => {
        setImmediate(resolve);
      });
    await tick();
    assert.deepEqual(
      open.map((dialog) => dialog.sessionId),
      ["s1"],
    );
    open[0].resolve(false);
    await first;
    await tick();
    assert.deepEqual(
      open.map((dialog) => dialog.sessionId),
      ["s1", "s2"],
    );
    open[1].resolve(true);
    assert.equal(await second, true);
  });

  it("counts a dialog nobody answers as unanswered, without holding up the server's next", async () => {
    const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-consent-")), "c.json");
    const shown = [];
    let answerFirst;
    const consent = createMacChromeConsent({
      file,
      askTimeoutMs: 50,
      showDialog: (options) =>
        new Promise((resolve) => {
          shown.push(options.sessionId);
          if (options.sessionId === "s1") answerFirst = resolve;
          else resolve(true);
        }),
    });
    assert.equal(await consent.ask(SERVER, "s1"), false, "unanswered, so not allowed");
    assert.equal(consent.get(SERVER, "s1"), undefined, "and nothing saved");
    assert.equal(await consent.ask(SERVER, "s2"), true);
    assert.deepEqual(shown, ["s1", "s2"]);
    answerFirst(true);
    await new Promise((resolve) => {
      setImmediate(resolve);
    });
    assert.equal(consent.get(SERVER, "s1"), true, "a late answer is still saved");
  });

  it("keeps a session in use however old its answer, saving its use at most daily", async () => {
    let clock = Date.parse("2026-01-01T00:00:00Z");
    const { consent, file } = setup([true, true], { now: () => clock });
    await consent.ask(SERVER, "kept");
    await consent.ask(SERVER, "idle");
    const writes = () => fs.statSync(file).mtimeMs;
    for (let day = 0; day < 100; day += 1) {
      clock += 24 * 60 * 60 * 1000;
      assert.equal(consent.use(SERVER, "kept"), true);
    }
    const before = writes();
    clock += 60 * 1000;
    assert.equal(consent.use(SERVER, "kept"), true);
    assert.equal(writes(), before, "a use within the day isn't written");
    const saved = JSON.parse(fs.readFileSync(file, "utf8")).sessions;
    assert.ok(saved[`${SERVER}|kept`]);
    assert.equal(saved[`${SERVER}|idle`], undefined, "unused for 90 days");
    assert.equal(consent.use(SERVER, "never-asked"), false);
  });

  it("drops answers older than 90 days, and keeps at most the newest 1000", async () => {
    let clock = Date.parse("2026-01-01T00:00:00Z");
    const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-consent-")), "c.json");
    const consent = createMacChromeConsent({
      file,
      showDialog: async () => true,
      now: () => clock,
    });
    await consent.ask(SERVER, "old");
    clock += 91 * 24 * 60 * 60 * 1000;
    for (let index = 0; index < 1005; index += 1) {
      clock += 1;
      // oxlint-disable-next-line no-await-in-loop -- answers in order, newest last
      await consent.ask(SERVER, `s${index}`);
    }
    const saved = JSON.parse(fs.readFileSync(file, "utf8")).sessions;
    assert.equal(Object.keys(saved).length, 1000);
    assert.equal(saved[`${SERVER}|old`], undefined);
    assert.equal(saved[`${SERVER}|s0`], undefined, "the oldest beyond the cap goes");
    assert.ok(saved[`${SERVER}|s1004`]);
  });
});
