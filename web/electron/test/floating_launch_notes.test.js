"use strict";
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

const note = { sessionId: "conv_1", stableId: "a".repeat(32), text: "Fix the build", files: [] };
const show = { kind: "show", note };

test("a subscribed page is sent a note at once, and a later subscriber gets its queued notes", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const notes = createFloatingLaunchNotes({ log: () => {} });
  const subscribed = page();
  notes.addTaker(subscribed);
  notes.deliver(subscribed, note);
  assert.deepEqual(subscribed.sent, [[FLOATING_LAUNCH_NOTE_CHANNEL, show]]);

  const later = page();
  notes.deliver(later, note);
  assert.deepEqual(later.sent, []);
  notes.addTaker(later);
  assert.deepEqual(later.sent, [[FLOATING_LAUNCH_NOTE_CHANNEL, show]]);
});

test("a queued note expires with one log line, and is never sent", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const lines = [];
  const notes = createFloatingLaunchNotes({ log: (line) => lines.push(line) });
  const queued = page();
  notes.deliver(queued, note);
  t.mock.timers.tick(FLOATING_LAUNCH_NOTE_TIMEOUT_MS);
  assert.equal(lines.length, 1);
  notes.addTaker(queued);
  assert.deepEqual(queued.sent, []);
});

test("a withdrawal reaches the page holding the note, and a queued note is dropped", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const lines = [];
  const notes = createFloatingLaunchNotes({ log: (line) => lines.push(line) });
  const holding = page();
  notes.addTaker(holding);
  notes.deliver(holding, note);
  notes.withdraw("conv_1", note.stableId);
  assert.deepEqual(holding.sent.at(-1), [
    FLOATING_LAUNCH_NOTE_CHANNEL,
    { kind: "withdraw", sessionId: "conv_1", stableId: note.stableId },
  ]);

  const queued = page();
  const other = { ...note, stableId: "b".repeat(32) };
  notes.deliver(queued, other);
  notes.withdraw("conv_1", other.stableId);
  t.mock.timers.tick(FLOATING_LAUNCH_NOTE_TIMEOUT_MS);
  notes.addTaker(queued);
  assert.deepEqual(queued.sent, []);
  assert.deepEqual(lines, [], "a withdrawn note isn't logged as expired");
});

test("a window that goes away takes its queued notes with it, without a log line", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const lines = [];
  const notes = createFloatingLaunchNotes({ log: (line) => lines.push(line) });
  const gone = page();
  notes.deliver(gone, note);
  gone.emit("destroyed");
  t.mock.timers.tick(FLOATING_LAUNCH_NOTE_TIMEOUT_MS);
  assert.deepEqual(lines, []);
});
