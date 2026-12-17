import type { Pixel, PixelArtwork, PixelAvatarDefinition, PixelEmotion, PixelFrame } from "./types";
import { blinkPixelFrame, eyeComponents } from "./activities";
import { portraitFrame } from "./placement";

export const PIXEL_EMOTIONS = Object.freeze(
  [
    ["default", "DEFAULT"],
    ["happy", "HAPPY"],
    ["curious", "CURIOUS"],
    ["surprised", "SURPRISED"],
    ["sleepy", "SLEEPY"],
  ].map(([id, label]) => Object.freeze({ id, label })),
);
export const PIXEL_EMOTION_STEP_DURATION = 300;
const anatomy = new WeakMap<PixelArtwork, FaceAnatomy>(),
  cache = new WeakMap<
    PixelArtwork,
    WeakMap<PixelAvatarDefinition["colors"], Map<string, PixelFrame>>
  >();

function faceAnatomy(art: PixelArtwork): FaceAnatomy {
  if (anatomy.has(art)) return anatomy.get(art)!;
  const flat = Boolean(art.layers),
    ink = flat ? "i" : "E";
  const body = flat ? art.layers!.find((layer) => layer.id === "body")!.cells : art.cells;
  let groups = eyeComponents(art);
  // Small or unusually placed critter eyes can sit outside the blink detector's
  // preferred band. Use the nearest balanced pair without inventing face pixels.
  if (groups.length !== 2 && !flat) {
    const left: number[] = [],
      right: number[] = [];
    art.cells.forEach((role, index) => {
      const x = index % art.n,
        y = Math.floor(index / art.n);
      if (role === "E" && y >= art.n * 0.2 && y <= art.n * 0.8) {
        if (x < art.n * 0.45) left.push(index);
        if (x > art.n * 0.55) right.push(index);
      }
    });
    if (left.length && right.length) groups = [left, right];
    else {
      const single = art.cells.flatMap((role, index) => (role === "E" ? [index] : []));
      if (single.length && single.length <= 8) groups = [single];
    }
  }
  const eyes = groups
    .filter((group) => group.length)
    .map((group) => {
      const indices = new Set(group);
      if (!flat)
        for (const index of group) {
          // Include only a true 2×2 eye glint, never the critter's white fur.
          const x = index % art.n,
            y = Math.floor(index / art.n);
          if (x > 0 && art.cells[index - 1] === "W" && art.cells[(y + 1) * art.n + x - 1] === "E")
            indices.add(index - 1);
        }
      const cells = [...indices];
      const xs = cells.map((i) => i % art.n),
        ys = cells.map((i) => Math.floor(i / art.n));
      const left = Math.min(...xs),
        right = Math.max(...xs),
        top = Math.min(...ys),
        bottom = Math.max(...ys);
      const counts = new Map<string, number>();
      for (const index of cells) {
        const x = index % art.n,
          y = Math.floor(index / art.n);
        for (const [dx, dy] of [
          [-1, 0],
          [1, 0],
          [0, -1],
          [0, 1],
        ]) {
          const next = (y + dy) * art.n + x + dx,
            role = art.cells[next];
          if (x + dx < 0 || x + dx >= art.n || y + dy < 0 || y + dy >= art.n || indices.has(next))
            continue;
          if (["B", "L", "D", "W"].includes(role)) counts.set(role, (counts.get(role) || 0) + 1);
        }
      }
      const substrate = [...counts].sort((a, b) => b[1] - a[1])[0]?.[0] || "B";
      return {
        cells,
        cx: (left + right + 1) / 2,
        cy: (top + bottom + 1) / 2,
        bottom,
        restore: (index: number) => (flat ? body[index] : art.eyeBaseCells?.[index] || substrate),
      };
    })
    .sort((a, b) => a.cx - b.cx);
  const mouth = flat
    ? art
        .layers!.find((layer) => layer.id === "mouth")
        ?.cells.flatMap((role, i) => (role === "." ? [] : [i])) || []
    : [];
  const result = { eyes, mouth, body, ink, flat };
  anatomy.set(art, result);
  return result;
}

/** Whole native pixels; bodies, outlines, palettes and presentation fit stay intact. */
export function emotionPixelFrame(
  identity: PixelAvatarDefinition,
  art: PixelArtwork,
  emotion: PixelEmotion = "default",
  phase = 0,
  closed = false,
) {
  if (emotion === "default") return blinkPixelFrame(identity, art, closed);
  if (!PIXEL_EMOTIONS.some((item) => item.id === emotion))
    throw new RangeError(`Unknown Pixel Omni emotion: ${emotion}`);
  let palettes = cache.get(art);
  if (!palettes) cache.set(art, (palettes = new WeakMap()));
  let frames = palettes.get(identity.colors);
  if (!frames) palettes.set(identity.colors, (frames = new Map()));
  const step = ((Math.floor(phase) % 8) + 8) % 8,
    key = `${emotion}:${step}:${closed}`;
  if (frames.has(key)) return frames.get(key)!;
  const { eyes, mouth, body, ink, flat } = faceAnatomy(art);
  const grid = [...art.cells];
  const inside = (x: number, y: number) =>
    x >= 0 &&
    x < art.n &&
    y >= 0 &&
    y < art.n &&
    ![".", "o", "O", "T"].includes(body[y * art.n + x]);
  const put = (x: number, y: number, role = ink) => {
    if (inside(x, y)) grid[y * art.n + x] = role;
  };
  if (eyes.length) {
    const gap = eyes.length === 2 ? eyes[1].cx - eyes[0].cx : 4;
    const wide = Math.max(1, Math.min(3, Math.floor(gap - 1)));
    eyes.forEach((eye, side) => {
      const glyph: Pixel[] = [];
      const draw = (x: number, y: number, role = ink) => glyph.push({ x, y, role });
      const width = emotion === "happy" ? wide : Math.min(2, wide);
      const left = Math[side === 0 ? "floor" : "ceil"](eye.cx - width / 2);
      const top = Math.floor(eye.cy - 1);
      if (closed || (emotion === "sleepy" && step >= 2 && step <= 6)) {
        for (let x = 0; x < width; x++) draw(left + x, eye.bottom);
      } else if (emotion === "happy") {
        const dy = step >= 3 && step <= 5 ? -1 : 0;
        for (let x = 0; x < width; x++)
          draw(left + x, top + dy + (x === 0 || x === width - 1 ? 1 : 0));
      } else if (emotion === "sleepy") {
        for (let x = 0; x < width; x++) draw(left + x, top + 1);
      } else {
        const dx = emotion === "curious" ? [0, 0, 1, 1, 0, 0, -1, -1][step] : 0;
        const height = emotion === "surprised" && step >= 1 && step <= 5 ? 3 : 2;
        for (let y = 0; y < height; y++)
          for (let x = 0; x < width; x++) draw(left + x + dx, top + y);
        if (width === 2 && emotion !== "curious") draw(left + 1, top, flat ? "w" : "W");
      }
      const clearOfMouth = (pixel: Pixel) =>
        mouth.every(
          (index) =>
            Math.max(
              Math.abs(pixel.x - (index % art.n)),
              Math.abs(pixel.y - Math.floor(index / art.n)),
            ) > 1,
        );
      // Only lift an expression when its expanded glyph would touch the mouth.
      // Try complete glyphs first so tips never merge into smile corners.
      const candidates = [0, -1, -2].map((dy) =>
        glyph.map((pixel) => ({ ...pixel, y: pixel.y + dy })),
      );
      const fitted =
        candidates.find((pixels) =>
          pixels.every((pixel) => inside(pixel.x, pixel.y) && clearOfMouth(pixel)),
        ) ||
        candidates
          .map((pixels) =>
            pixels.filter((pixel) => inside(pixel.x, pixel.y) && clearOfMouth(pixel)),
          )
          .find((pixels) => pixels.length) ||
        [];
      if (fitted.length) {
        for (const index of eye.cells) grid[index] = eye.restore(index);
        for (const pixel of fitted) put(pixel.x, pixel.y, pixel.role);
      }
    });
    // Preserve critter noses/muzzles; only original portraits have an explicit
    // authored mouth layer that can be safely replaced independently.
    if (mouth.length) {
      const xs = mouth.map((i) => i % art.n),
        ys = mouth.map((i) => Math.floor(i / art.n));
      const cx = (Math.min(...xs) + Math.max(...xs) + 1) / 2;
      const cy = Math.round((Math.min(...ys) + Math.max(...ys)) / 2);
      if (emotion !== "happy" && emotion !== "curious") {
        for (const index of mouth) grid[index] = body[index];
        if (emotion === "sleepy") {
          const width = art.n >= 12 ? 2 : 1;
          for (let x = 0; x < width; x++) put(Math.floor(cx - width / 2) + x, cy);
        } else {
          const width = art.n >= 12 ? 2 : 1,
            height = emotion === "surprised" || step % 4 < 2 ? 2 : 1;
          for (let y = 0; y < height; y++)
            for (let x = 0; x < width; x++) put(Math.floor(cx - width / 2) + x, cy + y);
        }
      }
    }
  }
  const frame = portraitFrame(art, {
    tile: art.tile,
    colors: identity.colors,
    pixels: grid
      .flatMap((role, i) =>
        role === "."
          ? []
          : [{ x: (i % art.n) + art.pad, y: Math.floor(i / art.n) + art.pad, role }],
      )
      .concat(art.overflow || []),
  });
  if (frames.size >= 32) frames.delete(frames.keys().next().value!);
  frames.set(key, frame);
  return frame;
}

/** A separate unscaled foreground cue; it never moves the avatar or scene object. */
export function sleepyPixelFrame(identity: PixelAvatarDefinition, art: PixelArtwork, phase = 3) {
  const step = ((Math.floor(phase) % 8) + 8) % 8;
  const role = art.layers ? "o" : "O",
    pixels: Pixel[] = [];
  const shapes = [["111", "010", "111"], ["11", "01", "11"], ["11", "01"], ["1"]];
  const stages = [
    [0, -1, -1],
    [0, -1, -1],
    [0, 1, -1],
    [0, 1, 2],
    [1, 2, 3],
    [2, 3, -1],
    [3, -1, -1],
    [-1, -1, -1],
  ][step];
  const starts = [
    [art.tile - 9, 6],
    [art.tile - 5, 3],
    [art.tile - 2, 1],
  ];
  const rise = Math.floor(step / 2),
    drift = step >= 4 ? 1 : 0;
  for (let letter = 0; letter < stages.length; letter++) {
    if (stages[letter] < 0) continue;
    const glyph = shapes[stages[letter]];
    for (let y = 0; y < glyph.length; y++)
      for (let x = 0; x < glyph[y].length; x++) {
        const px = starts[letter][0] + x + drift,
          py = starts[letter][1] + y - Math.max(0, rise - (letter ? 1 : 0));
        if (glyph[y][x] === "1" && px >= 0 && px < art.tile && py >= 0 && py < art.tile)
          pixels.push({ x: px, y: py, role });
      }
  }
  return { tile: art.tile, colors: identity.colors, pixels };
}

interface FaceAnatomy {
  eyes: {
    cells: number[];
    cx: number;
    cy: number;
    bottom: number;
    restore: (index: number) => string;
  }[];
  mouth: number[];
  body: readonly string[];
  ink: string;
  flat: boolean;
}
