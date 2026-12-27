// Guards launch-note expiry, replacement, and explicit cleanup.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  NOTE_SHOW_MS,
  forgetLaunchNote,
  launchNoteFor,
  resetLaunchNotesForTest,
  setLaunchNote,
  withdrawLaunchNote,
} from "./launchNotes";

const note = (stableId: string) => ({ stableId, text: "Fix the build", files: [] });

describe("launch notes", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    resetLaunchNotesForTest();
    vi.useRealTimers();
  });

  it("hides a note after NOTE_SHOW_MS, so a copy that never arrives can't keep it on screen", () => {
    setLaunchNote("conv_1", note("a".repeat(32)));

    vi.advanceTimersByTime(NOTE_SHOW_MS - 1);
    expect(launchNoteFor("conv_1")).toBeDefined();
    vi.advanceTimersByTime(1);
    expect(launchNoteFor("conv_1")).toBeUndefined();
  });

  it("restarts the clock when a note replaces another", () => {
    setLaunchNote("conv_1", note("a".repeat(32)));
    vi.advanceTimersByTime(NOTE_SHOW_MS - 1000);
    setLaunchNote("conv_1", note("b".repeat(32)));

    vi.advanceTimersByTime(NOTE_SHOW_MS - 1000);
    expect(launchNoteFor("conv_1")).toMatchObject({ stableId: "b".repeat(32) });
    vi.advanceTimersByTime(1000);
    expect(launchNoteFor("conv_1")).toBeUndefined();
  });

  it("ends a note when it is withdrawn or forgotten, before its time is up", () => {
    setLaunchNote("conv_1", note("a".repeat(32)));
    withdrawLaunchNote("conv_1", "a".repeat(32));
    setLaunchNote("conv_2", note("b".repeat(32)));
    forgetLaunchNote("conv_2");

    expect(launchNoteFor("conv_1")).toBeUndefined();
    expect(launchNoteFor("conv_2")).toBeUndefined();
    // The old expiries were cleared with their notes, so nothing is left to fire.
    expect(vi.getTimerCount()).toBe(0);
  });
});
