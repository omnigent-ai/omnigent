"use strict";
// Tests for src/floating_launch_notes.js, run with `node --test`.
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
  const holding = page();
  notes.addTaker(holding, SERVER);
  notes.deliver(holding, note, SERVER);
  notes.withdraw("conv_1", note.stableId);
  assert.deepEqual(holding.sent.at(-1), [
    FLOATING_LAUNCH_NOTE_CHANNEL,
    { kind: "withdraw", sessionId: "conv_1", stableId: note.stableId },
  ]);

  const queued = page();
  const other = { ...note, stableId: "b".repeat(32) };
  notes.deliver(queued, other, SERVER);
  notes.withdraw("conv_1", other.stableId);
  t.mock.timers.tick(FLOATING_LAUNCH_NOTE_TIMEOUT_MS);
  notes.addTaker(queued, SERVER);
  assert.deepEqual(queued.sent, []);
  assert.deepEqual(lines, [], "a withdrawn note isn't logged as expired");
});

test("a settlement drops the note without sending its window anything, and later withdrawals reach none", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const notes = createFloatingLaunchNotes({ log: () => {} });
  const holding = page();
  notes.addTaker(holding, SERVER);
  notes.deliver(holding, note, SERVER);
  notes.settle("conv_1", note.stableId);
  notes.withdraw("conv_1", note.stableId);
  assert.deepEqual(holding.sent, [[FLOATING_LAUNCH_NOTE_CHANNEL, show]]);
});

test("a queued note that settles is dropped unsent", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const notes = createFloatingLaunchNotes({ log: () => {} });
  const queued = page();
  notes.deliver(queued, note, SERVER);
  notes.settle("conv_1", note.stableId);
  notes.addTaker(queued, SERVER);
  assert.deepEqual(queued.sent, []);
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

test("a panel that goes away withdraws the notes it delivered, sent or queued", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const notes = createFloatingLaunchNotes({ log: () => {} });
  const panel = page();
  const holding = page();
  notes.addTaker(holding, SERVER);
  notes.deliver(holding, note, SERVER, panel);
  const queued = page();
  notes.deliver(queued, { ...note, stableId: "b".repeat(32) }, SERVER, panel);

  panel.emit("render-process-gone");

  assert.deepEqual(holding.sent.at(-1), [
    FLOATING_LAUNCH_NOTE_CHANNEL,
    { kind: "withdraw", sessionId: "conv_1", stableId: note.stableId },
  ]);
  notes.addTaker(queued, SERVER);
  assert.deepEqual(queued.sent, [], "the queued note went with its panel");
});

test("a document that is replaced takes its shown notes, so a later withdrawal reaches none", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const notes = createFloatingLaunchNotes({ log: () => {} });
  const holding = page();
  notes.addTaker(holding, SERVER);
  notes.deliver(holding, note, SERVER);
  notes.forgetTaker(holding);
  notes.withdraw("conv_1", note.stableId);
  assert.deepEqual(holding.sent, [[FLOATING_LAUNCH_NOTE_CHANNEL, show]]);
});

test("a window that goes away drops its notes, so a later withdrawal sends nothing", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const lines = [];
  const notes = createFloatingLaunchNotes({ log: (line) => lines.push(line) });
  const gone = page();
  notes.addTaker(gone, SERVER);
  notes.deliver(gone, note, SERVER);
  gone.emit("destroyed");
  notes.withdraw("conv_1", note.stableId);
  t.mock.timers.tick(FLOATING_LAUNCH_NOTE_TIMEOUT_MS);
  assert.deepEqual(lines, []);
  assert.deepEqual(gone.sent, [[FLOATING_LAUNCH_NOTE_CHANNEL, show]]);
});
