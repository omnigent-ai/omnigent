import { afterEach, beforeEach, describe, expect, it } from "vitest";

import {
  MAX_REMEMBERED_SESSION_SPACES,
  MAX_REMEMBERED_SPACES,
  SPACE_FULL_SCREEN_STORAGE_KEY,
  emptySpaceFullScreenModes,
  readSpaceFullScreenModes,
  rememberMostRecent,
  sessionSpaceKey,
  writeSpaceFullScreenModes,
} from "./spaceFullScreenPreferences";

beforeEach(() => localStorage.clear());
afterEach(() => localStorage.clear());

describe("rememberMostRecent", () => {
  it("makes the written key the most recent and keeps the others", () => {
    const first = rememberMostRecent(new Map([["a", true]]), "b", false, 10);
    const second = rememberMostRecent(first, "a", false, 10);
    expect([...second.keys()]).toEqual(["b", "a"]);
    expect(second.get("a")).toBe(false);
  });

  it("drops the least recent keys past the limit, and leaves the map it was given alone", () => {
    const original = new Map([
      ["a", true],
      ["b", true],
    ]);
    const next = rememberMostRecent(original, "c", true, 2);
    expect([...next.keys()]).toEqual(["b", "c"]);
    expect([...original.keys()]).toEqual(["a", "b"]);
  });

  it("keeps integer-looking keys in write order, since it uses a Map", () => {
    const next = rememberMostRecent(new Map([["2", true]]), "1", false, 10);
    expect([...next.keys()]).toEqual(["2", "1"]);
  });
});

describe("sessionSpaceKey", () => {
  it("keeps IDs that contain separators apart", () => {
    expect(sessionSpaceKey("a\nb", "c")).not.toBe(sessionSpaceKey("a", "b\nc"));
    expect(sessionSpaceKey("a", "b")).not.toBe(sessionSpaceKey("b", "a"));
  });
});

describe("reading and writing the remembered modes", () => {
  it("reads nothing from an empty browser", () => {
    const modes = readSpaceFullScreenModes();
    expect(modes.spaces.size).toBe(0);
    expect(modes.sessionSpaces.size).toBe(0);
  });

  it("round-trips both scopes through storage", () => {
    const modes = emptySpaceFullScreenModes();
    modes.spaces.set("space-a", false);
    modes.sessionSpaces.set(sessionSpaceKey("conv_1", "space-a"), {
      sessionId: "conv_1",
      spaceId: "space-a",
      fullScreen: true,
    });

    writeSpaceFullScreenModes(modes);
    const restored = readSpaceFullScreenModes();

    expect(restored.spaces.get("space-a")).toBe(false);
    expect(restored.sessionSpaces.get(sessionSpaceKey("conv_1", "space-a"))).toEqual({
      sessionId: "conv_1",
      spaceId: "space-a",
      fullScreen: true,
    });
  });

  it("stores under one key in a versioned JSON form", () => {
    const modes = emptySpaceFullScreenModes();
    modes.spaces.set("space-a", true);
    writeSpaceFullScreenModes(modes);
    expect(JSON.parse(localStorage.getItem(SPACE_FULL_SCREEN_STORAGE_KEY) ?? "null")).toEqual({
      version: 1,
      spaces: [{ space: "space-a", fullScreen: true }],
      sessionSpaces: [],
    });
  });

  it("removes the key when nothing is remembered", () => {
    writeSpaceFullScreenModes(emptySpaceFullScreenModes());
    expect(localStorage.getItem(SPACE_FULL_SCREEN_STORAGE_KEY)).toBeNull();
  });

  it.each([
    ["corrupt JSON", "{not json"],
    [
      "an unknown version",
      JSON.stringify({ version: 2, spaces: [{ space: "a", fullScreen: true }] }),
    ],
    ["a non-object", JSON.stringify([1, 2])],
  ])("falls back to nothing remembered for %s", (_label, stored) => {
    localStorage.setItem(SPACE_FULL_SCREEN_STORAGE_KEY, stored);
    expect(readSpaceFullScreenModes().spaces.size).toBe(0);
  });

  it("skips malformed entries and keeps the valid ones", () => {
    localStorage.setItem(
      SPACE_FULL_SCREEN_STORAGE_KEY,
      JSON.stringify({
        version: 1,
        spaces: [
          { space: "a", fullScreen: false },
          { space: 7, fullScreen: true },
          { space: "b", fullScreen: "yes" },
          "not an entry",
        ],
        sessionSpaces: [
          { session: "conv_1", space: "a", fullScreen: true },
          { session: "conv_1", fullScreen: true },
        ],
      }),
    );
    const modes = readSpaceFullScreenModes();
    expect([...modes.spaces.entries()]).toEqual([["a", false]]);
    expect(modes.sessionSpaces.size).toBe(1);
  });

  it("keeps only the most recent entries of each list when reading", () => {
    const spaces = Array.from({ length: MAX_REMEMBERED_SPACES + 5 }, (_, index) => ({
      space: `space-${index}`,
      fullScreen: true,
    }));
    localStorage.setItem(
      SPACE_FULL_SCREEN_STORAGE_KEY,
      JSON.stringify({ version: 1, spaces, sessionSpaces: [] }),
    );
    const modes = readSpaceFullScreenModes();
    expect(modes.spaces.size).toBe(MAX_REMEMBERED_SPACES);
    expect(modes.spaces.has("space-0")).toBe(false);
    expect(modes.spaces.has(`space-${MAX_REMEMBERED_SPACES + 4}`)).toBe(true);
  });

  it("writes no more than the session-space limit", () => {
    const modes = emptySpaceFullScreenModes();
    for (let index = 0; index < MAX_REMEMBERED_SESSION_SPACES + 1; index += 1) {
      modes.sessionSpaces = rememberMostRecent(
        modes.sessionSpaces,
        sessionSpaceKey(`conv_${index}`, "space-a"),
        { sessionId: `conv_${index}`, spaceId: "space-a", fullScreen: true },
        MAX_REMEMBERED_SESSION_SPACES,
      );
    }
    writeSpaceFullScreenModes(modes);
    expect(readSpaceFullScreenModes().sessionSpaces.size).toBe(MAX_REMEMBERED_SESSION_SPACES);
  });
});
