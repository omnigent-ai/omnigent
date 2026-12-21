import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  createRowReadAhead,
  formatRowReadAhead,
  resetRowReadAheadForTests,
  ROW_READ_AHEAD_DELAY_MS,
  ROW_READ_AHEAD_PER_MINUTE,
  rowReadAheadAllowedAt,
  takeRowReadAhead,
} from "./rowReadAhead";

/** A read-ahead whose starts and ends the test reads back, as `start:url:trigger` and `end:url`. */
function readAhead({ refuse = false }: { refuse?: boolean } = {}) {
  const events: string[] = [];
  const controller = createRowReadAhead({
    setTimer: (work, ms) => {
      const handle = setTimeout(work, ms);
      return () => clearTimeout(handle);
    },
    start: (url, trigger) => {
      if (refuse) return null;
      events.push(`start:${url}:${trigger}`);
      return () => events.push(`end:${url}`);
    },
  });
  return { controller, events };
}

const rest = () => vi.advanceTimersByTime(ROW_READ_AHEAD_DELAY_MS);

beforeEach(() => {
  vi.useFakeTimers();
  resetRowReadAheadForTests();
});
afterEach(() => {
  vi.useRealTimers();
});

describe("a row's read-ahead", () => {
  it("starts once the pointer rests on a row, and ends as it leaves", () => {
    const { controller, events } = readAhead();
    controller.pointerEnter("a");
    vi.advanceTimersByTime(ROW_READ_AHEAD_DELAY_MS - 1);
    expect(events).toEqual([]);
    vi.advanceTimersByTime(1);
    expect(events).toEqual(["start:a:pointer"]);
    controller.pointerLeave("a");
    expect(events).toEqual(["start:a:pointer", "end:a"]);
  });

  it("sends nothing for rows the pointer sweeps across", () => {
    const { controller, events } = readAhead();
    for (const url of ["a", "b", "c"]) {
      controller.pointerEnter(url);
      vi.advanceTimersByTime(ROW_READ_AHEAD_DELAY_MS / 3);
      controller.pointerLeave(url);
    }
    rest();
    expect(events).toEqual([]);
  });

  it("reads one row at a time: a newer rest ends the row before it", () => {
    const { controller, events } = readAhead();
    controller.pointerEnter("a");
    rest();
    // The pointer moves on without a leave, as across a row's own children.
    controller.pointerEnter("b");
    rest();
    expect(events).toEqual(["start:a:pointer", "end:a", "start:b:pointer"]);
  });

  it("names the keyboard when its active row is the rest, and follows the latest one", () => {
    const { controller, events } = readAhead();
    controller.pointerEnter("a");
    rest();
    controller.focus("b");
    rest();
    expect(events).toEqual(["start:a:pointer", "end:a", "start:b:keyboard"]);
    // The pointer leaving its row, no longer read ahead, changes nothing.
    controller.pointerLeave("a");
    expect(events).toEqual(["start:a:pointer", "end:a", "start:b:keyboard"]);
    // The keyboard moving off ends it.
    controller.focus(null);
    expect(events).toEqual(["start:a:pointer", "end:a", "start:b:keyboard", "end:b"]);
  });

  it("keeps a row the pointer and the keyboard both rest on until both leave", () => {
    const { controller, events } = readAhead();
    controller.focus("a");
    controller.pointerEnter("a");
    rest();
    expect(events).toEqual(["start:a:keyboard"]);
    controller.pointerLeave("a");
    expect(events).toEqual(["start:a:keyboard"]);
    controller.focus(null);
    expect(events).toEqual(["start:a:keyboard", "end:a"]);
  });

  it("keeps the keyboard's rest when the pointer sweeps across another row meanwhile", () => {
    const { controller, events } = readAhead();
    controller.focus("a");
    vi.advanceTimersByTime(ROW_READ_AHEAD_DELAY_MS / 3);
    controller.pointerEnter("b");
    vi.advanceTimersByTime(ROW_READ_AHEAD_DELAY_MS / 3);
    controller.pointerLeave("b");
    rest();
    expect(events).toEqual(["start:a:keyboard"]);
  });

  it("ends everything at once when asked, a rest still under the delay included", () => {
    const { controller, events } = readAhead();
    controller.focus("a");
    rest();
    controller.pointerEnter("b");
    controller.endAll();
    rest();
    expect(events).toEqual(["start:a:keyboard", "end:a"]);
    // A source that rested before starts again on its next rest.
    controller.focus("a");
    rest();
    expect(events).toEqual(["start:a:keyboard", "end:a", "start:a:keyboard"]);
  });

  it("remembers nothing when a row doesn't start, so leaving it ends nothing", () => {
    const { controller, events } = readAhead({ refuse: true });
    controller.pointerEnter("a");
    rest();
    controller.pointerLeave("a");
    expect(events).toEqual([]);
  });
});

describe("the window's allowance", () => {
  it("allows a dozen rows a minute, and more once the oldest is a minute old", () => {
    const starts: number[] = [];
    for (let index = 0; index < ROW_READ_AHEAD_PER_MINUTE; index += 1) {
      expect(rowReadAheadAllowedAt(starts, 1_000 + index)).toBe(true);
      starts.push(1_000 + index);
    }
    expect(rowReadAheadAllowedAt(starts, 30_000)).toBe(false);
    expect(rowReadAheadAllowedAt(starts, 61_000)).toBe(true);
    expect(starts).toHaveLength(ROW_READ_AHEAD_PER_MINUTE - 1);
  });

  it("counts every row the window starts, whichever list started it", () => {
    for (let index = 0; index < ROW_READ_AHEAD_PER_MINUTE; index += 1) {
      expect(takeRowReadAhead(1_000)).toBe(true);
    }
    expect(takeRowReadAhead(2_000)).toBe(false);
    expect(takeRowReadAhead(61_001)).toBe(true);
  });
});

describe("formatRowReadAhead", () => {
  it("names the trigger and what it did, and nothing about the pull request", () => {
    expect(formatRowReadAhead({ trigger: "pointer", outcome: "started", reads: 2 })).toBe(
      "[omnigent] pull request row read ahead trigger=pointer outcome=started reads=2",
    );
    expect(formatRowReadAhead({ trigger: "keyboard", outcome: "capped", reads: 0 })).toBe(
      "[omnigent] pull request row read ahead trigger=keyboard outcome=capped reads=0",
    );
  });
});
