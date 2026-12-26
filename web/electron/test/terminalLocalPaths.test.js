"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");

const { registerTerminalLocalPaths, MAXIMUM_ITEMS } = require("../src/terminalLocalPaths");
const { isHostThisMachine } = require("../src/hostIdentity");

const SERVER = "https://omnigent.example.com";
const LOCAL_HOST = "host_local";

/** A page's webContents: its main frame, and the navigation and teardown events main watches. */
function page(id = 1) {
  const sender = new EventEmitter();
  sender.id = id;
  sender.mainFrame = { url: `${SERVER}/c/conv_1` };
  return sender;
}

function eventFrom(sender, frame = sender.mainFrame) {
  return { sender, senderFrame: frame };
}

/**
 * Register the real handlers against fakes. `existing` lists the paths on disk; `stat` overrides
 * the lstat fake; `hostIsLocal` and `serverUrl` may be changed mid-request.
 */
function harness({
  platform = "darwin",
  existing = [],
  stat,
  trusted = () => true,
  hostCheck,
} = {}) {
  const handlers = new Map();
  const listeners = new Map();
  const state = { hostIsLocal: true, serverUrl: SERVER, hostChecks: [], logs: [], stats: [] };
  const timers = [];
  registerTerminalLocalPaths({
    ipcMain: {
      handle: (channel, handler) => handlers.set(channel, handler),
      on: (channel, listener) => listeners.set(channel, listener),
    },
    isPinnedOriginSender: (event) => trusted(event),
    serverUrlForEvent: () => state.serverUrl,
    isHostThisMachine: (input) => {
      state.hostChecks.push(input);
      if (hostCheck) return hostCheck(input);
      return state.hostIsLocal && input.hostId === LOCAL_HOST && input.serverUrl === SERVER;
    },
    platform,
    lstat: (target) => {
      state.stats.push(target);
      if (stat) return stat(target);
      return existing.includes(target)
        ? Promise.resolve({})
        : Promise.reject(Object.assign(new Error("missing"), { code: "ENOENT" }));
    },
    setTimer: (callback) => {
      timers.push(callback);
      return timers.length - 1;
    },
    clearTimer: () => {},
    logger: { debug: (message) => state.logs.push(message) },
  });
  return {
    state,
    ask: (event, body) => handlers.get("omnigent:terminal-local-paths")(event, body),
    cancel: (event, requestId) =>
      listeners.get("omnigent:terminal-local-paths-cancel")(event, requestId),
    fireTimers: () => timers.splice(0).forEach((callback) => callback()),
  };
}

function request(paths, overrides = {}) {
  return { requestId: "drop-1", sessionHostId: LOCAL_HOST, paths, ...overrides };
}

const FILE = "/Users/example/Desktop/shot one.png";
const FOLDER = "/Users/example/Some Folder";

/** A pending lstat the test settles by hand. */
function deferredStat() {
  const pending = [];
  return {
    stat: () =>
      new Promise((resolve, reject) => {
        pending.push({ resolve, reject });
      }),
    settleAll: () => pending.splice(0).forEach(({ resolve }) => resolve({})),
    count: () => pending.length,
  };
}

describe("terminal local paths", () => {
  it("answers a dropped file's and folder's own paths in drop order", async () => {
    const h = harness({ existing: [FILE, FOLDER] });
    const sender = page();

    const answer = await h.ask(eventFrom(sender), request([FOLDER, FILE]));

    assert.deepEqual(answer, { ok: true, paths: [FOLDER, FILE] });
    assert.deepEqual(h.state.stats, [FOLDER, FILE]);
    // The host was checked before and after the stat, against the window's own server.
    assert.deepEqual(h.state.hostChecks, [
      { hostId: LOCAL_HOST, serverUrl: SERVER },
      { hostId: LOCAL_HOST, serverUrl: SERVER },
    ]);
  });

  it("refuses an untrusted sender before any other check", async () => {
    const h = harness({ existing: [FILE], trusted: () => false });

    assert.deepEqual(await h.ask(eventFrom(page()), request([FILE])), {
      ok: false,
      refused: "untrusted_sender",
    });
    assert.deepEqual(h.state.stats, []);
    assert.deepEqual(h.state.hostChecks, []);
  });

  // The origin check alone can't tell a same-origin subframe from the page itself.
  it("refuses a subframe of the pinned page", async () => {
    const h = harness({ existing: [FILE] });
    const sender = page();

    const answer = await h.ask(eventFrom(sender, { url: `${SERVER}/embedded` }), request([FILE]));

    assert.deepEqual(answer, { ok: false, refused: "untrusted_sender" });
    assert.deepEqual(h.state.stats, []);
  });

  it("refuses on Windows, where paths aren't POSIX shell words", async () => {
    const h = harness({ platform: "win32", existing: [FILE] });

    assert.deepEqual(await h.ask(eventFrom(page()), request([FILE])), {
      ok: false,
      refused: "unsupported_platform",
    });
    assert.deepEqual(h.state.stats, []);
  });

  for (const [name, body] of [
    ["no request", undefined],
    ["a request ID with a slash", request([FILE], { requestId: "a/b" })],
    ["an over-long request ID", request([FILE], { requestId: "x".repeat(65) })],
    ["no session host", request([FILE], { sessionHostId: "" })],
    ["no items", request([])],
    ["too many items", request(Array.from({ length: MAXIMUM_ITEMS + 1 }, (_, i) => `/f${i}`))],
    ["a non-string item", request([FILE, 42])],
    ["a relative path", request(["Desktop/shot.png"])],
  ]) {
    it(`refuses ${name} before reading anything`, async () => {
      const h = harness({ existing: [FILE] });

      assert.deepEqual(await h.ask(eventFrom(page()), body), {
        ok: false,
        refused: "invalid_request",
      });
      assert.deepEqual(h.state.stats, []);
      assert.deepEqual(h.state.hostChecks, []);
    });
  }

  it("answers the most items a drop may carry", async () => {
    const items = Array.from({ length: MAXIMUM_ITEMS }, (_, i) => `/Users/example/f${i}`);
    const h = harness({ existing: items });

    assert.deepEqual(await h.ask(eventFrom(page()), request(items)), { ok: true, paths: items });
  });

  // A File the page made, or a string, has no path; nothing is answered then.
  it("answers no paths when an item has none of its own", async () => {
    const h = harness({ existing: [FILE] });

    assert.deepEqual(await h.ask(eventFrom(page()), request([FILE, ""])), {
      ok: false,
      refused: "no_path",
    });
    assert.deepEqual(h.state.stats, []);
  });

  it("answers no paths when any item is gone", async () => {
    const h = harness({ existing: [FILE] });

    assert.deepEqual(await h.ask(eventFrom(page()), request([FILE, FOLDER])), {
      ok: false,
      refused: "no_path",
    });
  });

  it("answers no paths when a stat outlasts its timeout", async () => {
    const slow = deferredStat();
    const h = harness({ stat: slow.stat });

    const pending = h.ask(eventFrom(page()), request([FILE]));
    h.fireTimers();

    assert.deepEqual(await pending, { ok: false, refused: "no_path" });
  });

  it("refuses a session that isn't on this machine, before reading anything", async () => {
    const h = harness({ existing: [FILE] });

    assert.deepEqual(
      await h.ask(eventFrom(page()), request([FILE], { sessionHostId: "host_remote" })),
      { ok: false, refused: "not_local" },
    );
    assert.deepEqual(h.state.stats, []);
  });

  it("refuses when this machine's host serves another server", async () => {
    const h = harness({ existing: [FILE] });
    h.state.serverUrl = "https://other.example.com";

    assert.deepEqual(await h.ask(eventFrom(page()), request([FILE])), {
      ok: false,
      refused: "not_local",
    });
  });

  for (const [name, change] of [
    ["the host stops being this machine", (state) => (state.hostIsLocal = false)],
    ["the window's server changes", (state) => (state.serverUrl = "https://other.example.com")],
  ]) {
    it(`answers changed when ${name} during the stat`, async () => {
      const slow = deferredStat();
      const h = harness({ stat: slow.stat });

      const pending = h.ask(eventFrom(page()), request([FILE]));
      change(h.state);
      slow.settleAll();

      assert.deepEqual(await pending, { ok: false, refused: "changed" });
    });
  }

  // The checker main passes: it reads this machine's identity and enrollment on every call.
  for (const [name, change] of [
    ["enrollment ends", (cli) => (cli.enrolled = false)],
    ["this machine's host ID changes", (cli) => (cli.hostId = "other")],
  ]) {
    it(`answers changed when ${name} during the stat, with the production host check`, async () => {
      const cli = {
        enrolled: true,
        // Bare IDs, as config and sessions hold them; a daemon record may keep the old prefix.
        hostId: "local",
        readLocalHostId: () => cli.hostId,
        liveDaemonRecordFor: (serverUrl) =>
          cli.enrolled && serverUrl === SERVER ? { host_id: "host_local" } : null,
      };
      const slow = deferredStat();
      const h = harness({ stat: slow.stat, hostCheck: (input) => isHostThisMachine(input, cli) });

      const pending = h.ask(eventFrom(page()), request([FILE], { sessionHostId: "local" }));
      change(cli);
      slow.settleAll();

      assert.deepEqual(await pending, { ok: false, refused: "changed" });
      assert.equal(h.state.hostChecks.length, 2);
    });
  }

  it("cancels a request for the page that started it", async () => {
    const slow = deferredStat();
    const h = harness({ stat: slow.stat });
    const sender = page();

    const pending = h.ask(eventFrom(sender), request([FILE]));
    h.cancel(eventFrom(sender), "drop-1");

    assert.deepEqual(await pending, { ok: false, refused: "cancelled" });
  });

  it("ignores a cancel from another page, or from a subframe", async () => {
    const slow = deferredStat();
    const h = harness({ stat: slow.stat });
    const sender = page(1);

    const pending = h.ask(eventFrom(sender), request([FILE]));
    h.cancel(eventFrom(page(2)), "drop-1");
    h.cancel(eventFrom(sender, { url: `${SERVER}/embedded` }), "drop-1");
    slow.settleAll();

    assert.deepEqual(await pending, { ok: true, paths: [FILE] });
  });

  it("cancels a page's requests when it navigates or closes", async () => {
    for (const leave of [
      (sender) => sender.emit("did-start-navigation", {}, `${SERVER}/other`, false, true),
      (sender) => sender.emit("destroyed"),
    ]) {
      const slow = deferredStat();
      const h = harness({ stat: slow.stat });
      const sender = page();

      const pending = h.ask(eventFrom(sender), request([FILE]));
      leave(sender);

      // oxlint-disable-next-line no-await-in-loop -- each way of leaving gets its own page.
      assert.deepEqual(await pending, { ok: false, refused: "cancelled" });
    }
  });

  it("keeps a request through an in-page navigation", async () => {
    const slow = deferredStat();
    const h = harness({ stat: slow.stat });
    const sender = page();

    const pending = h.ask(eventFrom(sender), request([FILE]));
    sender.emit("did-start-navigation", {}, `${SERVER}/c/conv_2`, true, true);
    slow.settleAll();

    assert.deepEqual(await pending, { ok: true, paths: [FILE] });
  });

  it("refuses a second request with the same ID while the first runs", async () => {
    const slow = deferredStat();
    const h = harness({ stat: slow.stat });
    const sender = page();

    const first = h.ask(eventFrom(sender), request([FILE]));
    assert.deepEqual(await h.ask(eventFrom(sender), request([FILE])), {
      ok: false,
      refused: "duplicate_request",
    });
    slow.settleAll();
    assert.deepEqual(await first, { ok: true, paths: [FILE] });
  });

  it("never logs a path", async () => {
    const h = harness({ existing: [] });

    await h.ask(eventFrom(page()), request([FILE]));
    await h.ask(eventFrom(page()), request([FILE], { sessionHostId: "host_remote" }));

    assert.ok(h.state.logs.length > 0);
    for (const line of h.state.logs) assert.ok(!line.includes("/Users/"), line);
  });
});
