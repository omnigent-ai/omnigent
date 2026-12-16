// Guards the avatar dissolve: blank midpoint, intact endpoints and untouched source artwork.
import { describe, expect, it } from "vitest";
import { otto } from "@/components/pixelAvatars/avatars/otto";
import { quill } from "@/components/pixelAvatars/avatars/quill";
import { AVATAR_DISSOLVE_STEPS, createAvatarDissolveFrames } from "./pixelAvatarDissolve";
import { chooseRandomHomeAvatar } from "./pixelAvatarPool";

describe("homepage avatar artwork", () => {
  it("dissolves different avatar sizes through an empty frame with valid colors and paths", () => {
    const before = JSON.stringify([otto, quill]);
    const frames = createAvatarDissolveFrames(otto, quill);
    expect(frames).toHaveLength(AVATAR_DISSOLVE_STEPS + 1);
    expect(frames[0]).toBe(otto);
    expect(frames.at(-1)).toBe(quill);
    expect(frames[AVATAR_DISSOLVE_STEPS / 2].frames[16].cells.every((role) => role === ".")).toBe(
      true,
    );
    // The frames beside each endpoint still draw pixels, so the checks below are not vacuous.
    for (const frame of [frames[1], frames.at(-2)!]) {
      expect(frame.frames[16].cells.some((role) => role !== ".")).toBe(true);
    }
    for (const frame of frames.slice(1, -1)) {
      const art = frame.frames[16];
      expect(art.cells).toHaveLength(art.tile * art.tile);
      for (const role of new Set(art.cells.filter((cellRole) => cellRole !== "."))) {
        expect(frame.colors[role]).toBeDefined();
        expect(art.paths[role]).toMatch(/^M/);
      }
    }
    expect(JSON.stringify([otto, quill])).toBe(before);
  });

  it("chooses unique bundled replacements until the pool is exhausted", () => {
    const excluded = new Set<string>();
    let avatar = chooseRandomHomeAvatar(excluded);
    while (avatar && excluded.size < 100) {
      expect(excluded.has(avatar.seed)).toBe(false);
      excluded.add(avatar.seed);
      avatar = chooseRandomHomeAvatar(excluded);
    }
    expect(excluded.size).toBe(52);
    expect(avatar).toBeUndefined();
  });
});
