"use strict";
// Guards launch-note delivery, withdrawal, and expiry across page lifetimes.
const { EventEmitter } = require("node:events");
const { test } = require("node:test");
const assert = require("node:assert/strict");
const {
  FLOATING_LAUNCH_NOTE_CHANNEL,
  FLOATING_LAUNCH_NOTE_TIMEOUT_MS,
  createFloatingLaunchNotes,
} = require("../src/floating_launch_notes");

/** A main window's webContents that records what it's sent. */
function page() {
  return Object.assign(new EventEmitter(), {
    sent: [],
    send(channel, data) {
      this.sent.push([channel, data]);
    },
  });
}

const SERVER = "https://a.example/omnigent";
const OTHER = "https://b.example/omnigent";
const note = { sessionId: "conv_1", stableId: "a".repeat(32), text: "Fix the build", files: [] };
const show = { kind: "show", note };
const withdrawal = { kind: "withdraw", sessionId: "conv_1", stableId: note.stableId };

test("a subscribed page is sent a note at once, and a later subscriber gets its queued notes", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const notes = createFloatingLaunchNotes({ log: () => {} });
  const subscribed = page();
  notes.addTaker(subscribed, SERVER);
  notes.deliver(subscribed, note, SERVER);
  assert.deepEqual(subscribed.sent, [[FLOATING_LAUNCH_NOTE_CHANNEL, show]]);

  const later = page();
  notes.deliver(later, note, SERVER);
  assert.deepEqual(later.sent, []);
  notes.addTaker(later, SERVER);
  assert.deepEqual(later.sent, [[FLOATING_LAUNCH_NOTE_CHANNEL, show]]);
});

test("a queued note expires with one log line, and is never sent", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const lines = [];
  const notes = createFloatingLaunchNotes({ log: (line) => lines.push(line) });
  const queued = page();
  notes.deliver(queued, note, SERVER);
  t.mock.timers.tick(FLOATING_LAUNCH_NOTE_TIMEOUT_MS);
  assert.equal(lines.length, 1);
  notes.addTaker(queued, SERVER);
  assert.deepEqual(queued.sent, []);
});

test("a withdrawal reaches the page holding the note, and a queued note is dropped unsent", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const lines = [];
  const notes = createFloatingLaunchNotes({ log: (line) => lines.push(line) });
  const panel = page();
  const holding = page();
  notes.addTaker(holding, SERVER);
  notes.deliver(holding, note, SERVER, panel);
  notes.withdraw("conv_1", note.stableId, panel);
  assert.deepEqual(holding.sent.at(-1), [FLOATING_LAUNCH_NOTE_CHANNEL, withdrawal]);

  const queued = page();
  const other = { ...note, stableId: "b".repeat(32) };
  notes.deliver(queued, other, SERVER, panel);
  notes.withdraw("conv_1", other.stableId, panel);
  t.mock.timers.tick(FLOATING_LAUNCH_NOTE_TIMEOUT_MS);
  notes.addTaker(queued, SERVER);
  assert.deepEqual(queued.sent, []);
  assert.deepEqual(lines, [], "a withdrawn note isn't logged as expired");
});

test("a settlement drops a shown note without sending its window anything, and later withdrawals reach none", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const notes = createFloatingLaunchNotes({ log: () => {} });
  const panel = page();
  const holding = page();
  notes.addTaker(holding, SERVER);
  notes.deliver(holding, note, SERVER, panel);
  notes.settle("conv_1", note.stableId, panel);
  notes.withdraw("conv_1", note.stableId, panel);
  assert.deepEqual(holding.sent, [[FLOATING_LAUNCH_NOTE_CHANNEL, show]]);
});

test("a queued note that settles still shows when its page subscribes, then is dropped", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const notes = createFloatingLaunchNotes({ log: () => {} });
  const panel = page();
  const queued = page();
  notes.deliver(queued, note, SERVER, panel);
  notes.settle("conv_1", note.stableId, panel);
  notes.addTaker(queued, SERVER);
  assert.deepEqual(queued.sent, [[FLOATING_LAUNCH_NOTE_CHANNEL, show]]);

  notes.withdraw("conv_1", note.stableId, panel);
  assert.equal(queued.sent.length, 1, "the flushed note has no entry left to withdraw");
});

test("a settled queued note that no page takes expires at the usual time", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const lines = [];
  const notes = createFloatingLaunchNotes({ log: (line) => lines.push(line) });
  const panel = page();
  const queued = page();
  notes.deliver(queued, note, SERVER, panel);
  notes.settle("conv_1", note.stableId, panel);
  t.mock.timers.tick(FLOATING_LAUNCH_NOTE_TIMEOUT_MS);
  assert.equal(lines.length, 1);
  notes.addTaker(queued, SERVER);
  assert.deepEqual(queued.sent, []);
});

test("only the panel that delivered a note can settle or withdraw it", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const notes = createFloatingLaunchNotes({ log: () => {} });
  const panel = page();
  const intruder = page();
  const holding = page();
  notes.addTaker(holding, SERVER);
  notes.deliver(holding, note, SERVER, panel);
  notes.withdraw("conv_1", note.stableId, intruder);
  notes.settle("conv_1", note.stableId, intruder);
  assert.deepEqual(
    holding.sent,
    [[FLOATING_LAUNCH_NOTE_CHANNEL, show]],
    "another panel's calls are ignored",
  );

  notes.withdraw("conv_1", note.stableId, panel);
  assert.deepEqual(holding.sent.at(-1), [FLOATING_LAUNCH_NOTE_CHANNEL, withdrawal]);
});

test("a note for a page subscribed to another server is dropped at once, with no hold and no log", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const lines = [];
  const notes = createFloatingLaunchNotes({ log: (line) => lines.push(line) });
  const subscribed = page();
  notes.addTaker(subscribed, OTHER);
  notes.deliver(subscribed, note, SERVER);
  assert.deepEqual(subscribed.sent, []);
  t.mock.timers.tick(FLOATING_LAUNCH_NOTE_TIMEOUT_MS);
  assert.deepEqual(lines, []);
  notes.addTaker(subscribed, SERVER);
  assert.deepEqual(subscribed.sent, [], "nothing waits for that page");
});

test("a window that switches server drops the notes queued for its old one", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const notes = createFloatingLaunchNotes({ log: () => {} });
  const queued = page();
  notes.deliver(queued, note, SERVER);
  notes.addTaker(queued, OTHER);
  notes.addTaker(queued, SERVER);
  assert.deepEqual(queued.sent, [], "the note was dropped when the window changed server");
});

// A reload keeps the webContents, so only its navigation, not its destruction, ends its notes.
for (const goneEvent of ["destroyed", "render-process-gone", "did-navigate"]) {
  test(`a panel that goes away (${goneEvent}) withdraws the notes it delivered, sent or queued`, (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const notes = createFloatingLaunchNotes({ log: () => {} });
    const panel = page();
    const holding = page();
    notes.addTaker(holding, SERVER);
    notes.deliver(holding, note, SERVER, panel);
    const queued = page();
    notes.deliver(queued, { ...note, stableId: "b".repeat(32) }, SERVER, panel);

    panel.emit(goneEvent);

    assert.deepEqual(holding.sent.at(-1), [FLOATING_LAUNCH_NOTE_CHANNEL, withdrawal]);
    notes.addTaker(queued, SERVER);
    assert.deepEqual(queued.sent, [], "the queued note went with its panel");
  });

  test(`a settled queued note still reaches its page after its panel goes away (${goneEvent})`, (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const notes = createFloatingLaunchNotes({ log: () => {} });
    const panel = page();
    const queued = page();
    notes.deliver(queued, note, SERVER, panel);
    notes.settle("conv_1", note.stableId, panel);

    panel.emit(goneEvent);
    notes.addTaker(queued, SERVER);

    assert.deepEqual(queued.sent, [[FLOATING_LAUNCH_NOTE_CHANNEL, show]]);
  });
}

test("a document that is replaced takes its shown notes, but a queued note waits for its page", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const notes = createFloatingLaunchNotes({ log: () => {} });
  const panel = page();
  const holding = page();
  notes.addTaker(holding, SERVER);
  notes.deliver(holding, note, SERVER, panel);
  notes.forgetDocument(holding);
  notes.withdraw("conv_1", note.stableId, panel);
  assert.deepEqual(holding.sent, [[FLOATING_LAUNCH_NOTE_CHANNEL, show]]);

  const queued = page();
  const other = { ...note, stableId: "b".repeat(32) };
  notes.deliver(queued, other, SERVER, panel);
  notes.forgetDocument(queued);
  notes.addTaker(queued, SERVER);
  assert.deepEqual(queued.sent, [[FLOATING_LAUNCH_NOTE_CHANNEL, { kind: "show", note: other }]]);
});

test("a window that goes away drops its notes, so a later withdrawal sends nothing", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const lines = [];
  const notes = createFloatingLaunchNotes({ log: (line) => lines.push(line) });
  const panel = page();
  const gone = page();
  notes.addTaker(gone, SERVER);
  notes.deliver(gone, note, SERVER, panel);
  gone.emit("destroyed");
  notes.withdraw("conv_1", note.stableId, panel);
  t.mock.timers.tick(FLOATING_LAUNCH_NOTE_TIMEOUT_MS);
  assert.deepEqual(lines, []);
  assert.deepEqual(gone.sent, [[FLOATING_LAUNCH_NOTE_CHANNEL, show]]);
});
