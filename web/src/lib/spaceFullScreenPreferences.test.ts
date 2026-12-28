// Tests for the storage behind the remembered space full-screen modes.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  MAX_REMEMBERED_SESSION_SPACES,
  MAX_REMEMBERED_SPACES,
  SPACE_FULL_SCREEN_STORAGE_KEY,
  emptySpaceFullScreenModes,
  readSpaceFullScreenModes,
  rememberMostRecent,
  sessionSpaceKey,
  trimMostRecent,
  writeSpaceFullScreenModes,
} from "./spaceFullScreenPreferences";

beforeEach(() => localStorage.clear());
afterEach(() => {
  localStorage.clear();
  vi.restoreAllMocks();
});

/** Stores a space entry, so a test starts with the key present. */
function storeOneSpace() {
  const modes = emptySpaceFullScreenModes();
  modes.spaces.set("space-a", true);
  writeSpaceFullScreenModes(modes);
}

describe("rememberMostRecent", () => {
  it("makes the written key the most recent and keeps the others, numeric-looking keys included", () => {
    const first = rememberMostRecent(new Map([["a", true]]), "b", false, 10);
    const second = rememberMostRecent(first, "a", false, 10);
    expect([...second.keys()]).toEqual(["b", "a"]);
    expect(second.get("a")).toBe(false);

    // A Map keeps write order, where an object would put numeric-looking keys first.
    const numeric = rememberMostRecent(new Map([["2", true]]), "1", false, 10);
    expect([...numeric.keys()]).toEqual(["2", "1"]);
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
});

describe("trimMostRecent", () => {
  it("keeps the most recent entries and returns a map that fits as it is", () => {
    const map = new Map([
      ["a", 1],
      ["b", 2],
      ["c", 3],
    ]);
    expect([...trimMostRecent(map, 2).keys()]).toEqual(["b", "c"]);
    expect(trimMostRecent(map, 3)).toBe(map);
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
    expect(modes?.spaces.size).toBe(0);
    expect(modes?.sessionSpaces.size).toBe(0);
  });

  it("round-trips both scopes through storage", () => {
    const modes = emptySpaceFullScreenModes();
    modes.spaces.set("space-a", false);
    modes.sessionSpaces.set(sessionSpaceKey("conv_1", "space-a"), {
      sessionId: "conv_1",
      spaceId: "space-a",
      fullScreen: true,
    });

    expect(writeSpaceFullScreenModes(modes)).toBe(true);
    const restored = readSpaceFullScreenModes();

    expect(restored?.spaces.get("space-a")).toBe(false);
    expect(restored?.sessionSpaces.get(sessionSpaceKey("conv_1", "space-a"))).toEqual({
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

  it("removes a stored key once nothing is remembered", () => {
    storeOneSpace();
    expect(localStorage.getItem(SPACE_FULL_SCREEN_STORAGE_KEY)).not.toBeNull();

    expect(writeSpaceFullScreenModes(emptySpaceFullScreenModes())).toBe(true);
    expect(localStorage.getItem(SPACE_FULL_SCREEN_STORAGE_KEY)).toBeNull();
  });

  it.each([
    ["corrupt JSON", "{not json"],
    [
      "an unknown version",
      JSON.stringify({ version: 2, spaces: [{ space: "a", fullScreen: true }] }),
    ],
    ["a non-object", JSON.stringify([1, 2])],
  ])("reads nothing remembered from %s", (_label, stored) => {
    localStorage.setItem(SPACE_FULL_SCREEN_STORAGE_KEY, stored);
    expect(readSpaceFullScreenModes()?.spaces.size).toBe(0);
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
    expect([...(modes?.spaces.entries() ?? [])]).toEqual([["a", false]]);
    expect(modes?.sessionSpaces.size).toBe(1);
  });

  it("keeps only the most recent entries of each list when reading", () => {
    const spaces = Array.from({ length: MAX_REMEMBERED_SPACES + 5 }, (_, index) => ({
      space: `space-${index}`,
      fullScreen: true,
    }));
    const sessionSpaces = Array.from({ length: MAX_REMEMBERED_SESSION_SPACES + 5 }, (_, index) => ({
      session: `conv_${index}`,
      space: "space-a",
      fullScreen: false,
    }));
    localStorage.setItem(
      SPACE_FULL_SCREEN_STORAGE_KEY,
      JSON.stringify({ version: 1, spaces, sessionSpaces }),
    );

    const modes = readSpaceFullScreenModes();
    expect(modes?.spaces.size).toBe(MAX_REMEMBERED_SPACES);
    expect(modes?.spaces.has("space-0")).toBe(false);
    expect(modes?.spaces.has(`space-${MAX_REMEMBERED_SPACES + 4}`)).toBe(true);
    expect(modes?.sessionSpaces.size).toBe(MAX_REMEMBERED_SESSION_SPACES);
    expect(modes?.sessionSpaces.has(sessionSpaceKey("conv_0", "space-a"))).toBe(false);
    expect(
      modes?.sessionSpaces.has(
        sessionSpaceKey(`conv_${MAX_REMEMBERED_SESSION_SPACES + 4}`, "space-a"),
      ),
    ).toBe(true);
  });

  it("writes no more than either limit, keeping the most recent entries of each list", () => {
    const modes = emptySpaceFullScreenModes();
    for (let index = 0; index < MAX_REMEMBERED_SESSION_SPACES + 3; index += 1) {
      modes.sessionSpaces.set(sessionSpaceKey(`conv_${index}`, "space-a"), {
        sessionId: `conv_${index}`,
        spaceId: "space-a",
        fullScreen: true,
      });
    }
    for (let index = 0; index < MAX_REMEMBERED_SPACES + 1; index += 1) {
      modes.spaces.set(`space-${index}`, true);
    }

    writeSpaceFullScreenModes(modes);

    const stored = JSON.parse(localStorage.getItem(SPACE_FULL_SCREEN_STORAGE_KEY) ?? "null");
    expect(stored.sessionSpaces).toHaveLength(MAX_REMEMBERED_SESSION_SPACES);
    expect(stored.sessionSpaces.at(-1).session).toBe(`conv_${MAX_REMEMBERED_SESSION_SPACES + 2}`);
    expect(stored.sessionSpaces[0].session).toBe("conv_3");
    expect(stored.spaces).toHaveLength(MAX_REMEMBERED_SPACES);
    expect(stored.spaces.at(-1).space).toBe(`space-${MAX_REMEMBERED_SPACES}`);
    expect(stored.spaces[0].space).toBe("space-1");
  });
});

describe("storage that refuses access", () => {
  it("reads as unavailable, so the caller keeps its own modes", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });
    expect(readSpaceFullScreenModes()).toBeNull();
  });

  it("reports a refused write as a failure without throwing", () => {
    storeOneSpace();
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota exceeded");
    });
    const modes = emptySpaceFullScreenModes();
    modes.spaces.set("space-b", false);

    expect(writeSpaceFullScreenModes(modes)).toBe(false);
  });

  it("reports a refused removal as a failure without throwing", () => {
    storeOneSpace();
    vi.spyOn(Storage.prototype, "removeItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });

    expect(writeSpaceFullScreenModes(emptySpaceFullScreenModes())).toBe(false);
  });
});
