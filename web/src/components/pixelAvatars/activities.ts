import type {
  PixelArtwork,
  PixelAvatarDefinition,
  PixelFrame,
  PixelScene,
  SceneGrid,
} from "./types";
import { defaultPixelFrame, readingPixelFrame, READING_COLORS } from "./poses";
import { enterpriseScenePixels } from "./enterprise-scenes";
import { ENTERPRISE_OBJECTS } from "./enterprise-objects";
import { portraitFrame } from "./placement";
import { CHRISTMAS_COLORS, christmasPixelFrame } from "./christmas";

export const PIXEL_ACTIONS: readonly { id: PixelScene; label: string }[] = Object.freeze(
  [
    ["default", "DEFAULT"],
    ["reading", "READING"],
    ["searching", "SEARCHING"],
    ["thinking", "THINKING"],
    ["planning", "PLANNING"],
    ["fetching-data", "FETCHING DATA"],
    ["analyzing", "ANALYZING"],
    ["writing", "WRITING"],
    ["designing", "DESIGNING"],
    ["testing", "TESTING"],
    ["processing", "PROCESSING"],
    ["paused", "PAUSED"],
    ["stopped", "STOPPED"],
    ["waiting", "WAITING FOR YOU"],
    ["christmas", "CHRISTMAS"],
  ].map(([id, label]) => ({ id: id as PixelScene, label })),
);
export const PIXEL_ACTION_COLORS = Object.freeze({
  ...READING_COLORS,
  ...CHRISTMAS_COLORS,
  _gold: "#EAAF3D",
  _success: "#64B987",
  _glass: "#FFFFFF",
});
export const pixelActionStepDuration = (action: PixelScene) =>
  ["paused", "stopped", "christmas"].includes(action) ? Infinity : 500;
// Sequential enterprise actions begin at their first beat, rather than opening
// midway through a download, typing a line or dropping a block into place.
export const pixelActionInitialStep = (action: PixelScene) =>
  ENTERPRISE_OBJECTS.includes(action) ? 0 : 3;
const cache = new WeakMap<
  PixelArtwork,
  WeakMap<PixelAvatarDefinition["colors"], Map<string, PixelFrame>>
>();
const sceneGrids = new Map<string, SceneGrid>();

function cached(
  art: PixelArtwork,
  palette: PixelAvatarDefinition["colors"],
  key: string,
  create: () => PixelFrame,
) {
  let palettes = cache.get(art);
  if (!palettes) cache.set(art, (palettes = new WeakMap()));
  let frames = palettes.get(palette);
  if (!frames) palettes.set(palette, (frames = new Map()));
  if (!frames.has(key)) {
    if (frames.size >= 24) frames.delete(frames.keys().next().value!);
    frames.set(key, create());
  }
  return frames.get(key)!;
}

// Draw at the final pixel pitch so fitting cannot break the rim or thicken the handle.
function searchPixelFrame(identity: PixelAvatarDefinition, art: SceneGrid, step: number) {
  const limit = Math.min(art.n, Math.floor(art.tile * 0.6));
  const travel = limit <= 7 ? 1 : 2,
    diameter = limit - travel - 1;
  const center = (diameter - 1) / 2,
    radius = center + 0.2;
  const handleStart = Math.ceil(center + radius / Math.SQRT2),
    handleEnd = limit - travel - 1;
  const dx = Math.min(travel, [1, 1, 2, 2, 1, 1, 0, 0][step]);
  const left = art.tile - art.pad - limit,
    top = art.tile - art.pad - handleEnd - 2;
  const base = art.layers ? "b" : "B",
    outline = art.layers ? "o" : "O",
    pixels = [];
  const inside = (x: number, y: number) => Math.hypot(x - center, y - center) <= radius;
  for (let y = 0; y < diameter; y++)
    for (let x = 0; x < diameter; x++) {
      if (!inside(x, y)) continue;
      const rim = [
        [1, 0],
        [-1, 0],
        [0, 1],
        [0, -1],
      ].some(([ox, oy]) => !inside(x + ox, y + oy));
      const role = rim
        ? outline
        : Math.hypot(x - center, y - center) <= radius - 1.8
          ? "_glass"
          : base;
      pixels.push({ x: left + x + dx, y: top + y, role });
    }
  for (let p = handleStart; p <= handleEnd; p++) {
    pixels.push({ x: left + p + dx, y: top + p, role: outline });
    pixels.push({ x: left + p + dx, y: top + p + 1, role: outline });
  }
  return { tile: art.tile, colors: { ...identity.colors, ...PIXEL_ACTION_COLORS }, pixels };
}

export function actionPixelFrame(
  identity: PixelAvatarDefinition,
  art: PixelArtwork,
  action: PixelScene = "default",
  phase = 0,
) {
  if (action === "default")
    return cached(art, identity.colors, "default", () => defaultPixelFrame(identity, art));
  if (action === "christmas")
    return cached(art, identity.colors, "christmas", () => christmasPixelFrame(identity, art));
  const step = ((Math.floor(phase) % 8) + 8) % 8;
  // A single critter grid gives both collections identical object pixels.
  const flat = Boolean(art.layers),
    n = flat ? ({ 16: 16, 12: 14, 8: 10 } as Record<number, number>)[art.n]! : art.n;
  const key = `${n}:${flat}`;
  if (!sceneGrids.has(key)) {
    const pad = Math.floor(n / 8);
    sceneGrids.set(key, { n, pad, tile: n + pad * 2, cells: [], layers: flat ? [] : undefined });
  }
  const grid = sceneGrids.get(key)!;
  return cached(art, identity.colors, `${action}:shared:${step}`, () => {
    let frame;
    if (action === "reading") frame = readingPixelFrame(identity, grid, step);
    else if (action === "searching") frame = searchPixelFrame(identity, grid, step);
    else
      frame = {
        tile: grid.tile,
        colors: { ...identity.colors, ...PIXEL_ACTION_COLORS },
        pixels: enterpriseScenePixels(grid, action, step),
      };
    const offset = art.tile - art.pad - (grid.tile - grid.pad);
    const dx = action === "thinking" ? art.tile - grid.tile : offset;
    const dy = action === "thinking" ? 0 : offset;
    return {
      ...frame,
      tile: art.tile,
      pixels: frame.pixels.map((p) => ({ ...p, x: p.x + dx, y: p.y + dy })),
    };
  });
}

export function eyeComponents(art: PixelArtwork) {
  if (art.eyeGroups) return art.eyeGroups;
  if (art.layers)
    return ["eye-left", "eye-right"].map((part) =>
      art
        .layers!.find((layer) => layer.id === part)!
        .cells.flatMap((role, index) => (role === "." ? [] : [index])),
    );
  const seen = new Set<number>(),
    components: { group: number[]; x: number; y: number }[] = [];
  for (let index = 0; index < art.cells.length; index++) {
    if (art.cells[index] !== "E" || seen.has(index)) continue;
    const group = [],
      queue = [index];
    seen.add(index);
    while (queue.length) {
      const i = queue.pop()!;
      group.push(i);
      const x = i % art.n,
        y = Math.floor(i / art.n);
      for (const [nx, ny] of [
        [x - 1, y],
        [x + 1, y],
        [x, y - 1],
        [x, y + 1],
      ]) {
        const j = ny * art.n + nx;
        if (
          nx >= 0 &&
          nx < art.n &&
          ny >= 0 &&
          ny < art.n &&
          art.cells[j] === "E" &&
          !seen.has(j)
        ) {
          seen.add(j);
          queue.push(j);
        }
      }
    }
    const x = group.reduce((s, i) => s + (i % art.n) + 0.5, 0) / group.length,
      y = group.reduce((s, i) => s + Math.floor(i / art.n) + 0.5, 0) / group.length;
    if (y > art.n * 0.25 && y < art.n * 0.82 && group.length <= 8) components.push({ group, x, y });
  }
  let pair: number[][] | null = null,
    best = Infinity;
  for (const left of components)
    for (const right of components) {
      if (left.x >= art.n * 0.48 || right.x <= art.n * 0.52 || Math.abs(left.y - right.y) > 1)
        continue;
      const score =
        Math.abs(left.x - art.n * 0.32) +
        Math.abs(right.x - art.n * 0.68) +
        Math.abs(left.y - art.n * 0.55);
      if (score < best) {
        best = score;
        pair = [left.group, right.group];
      }
    }
  return pair || [];
}

export function blinkPixelFrame(
  identity: PixelAvatarDefinition,
  art: PixelArtwork,
  closed = false,
) {
  if (!closed) return actionPixelFrame(identity, art);
  return cached(art, identity.colors, "blink", () => {
    const frame = defaultPixelFrame(identity, art),
      grid = [...art.cells],
      groups = eyeComponents(art),
      ink = art.layers ? "i" : "E";
    for (const group of groups) {
      for (const index of group) {
        if (art.eyeBaseCells) grid[index] = art.eyeBaseCells[index];
        else if (art.layers) grid[index] = art.layers[0].cells[index];
        else {
          const x = index % art.n,
            y = Math.floor(index / art.n),
            near: string[] = [];
          for (const [dx, dy] of [
            [0, -1],
            [-1, 0],
            [1, 0],
            [0, 1],
          ]) {
            const role = art.cells[(y + dy) * art.n + x + dx];
            if (role && ![".", "E", "O", "T"].includes(role)) near.push(role);
          }
          grid[index] =
            near.sort(
              (a, b) => near.filter((r) => r === b).length - near.filter((r) => r === a).length,
            )[0] || "B";
        }
      }
      const xs = group.map((i) => i % art.n),
        ys = group.map((i) => Math.floor(i / art.n)),
        left = Math.min(...xs),
        right = Math.max(...xs),
        top = Math.min(...ys),
        bottom = Math.max(...ys);
      if (group.length === 1) continue;
      const squeeze = top === bottom,
        start = squeeze ? (left < art.n / 2 ? right : left) : left,
        end = squeeze ? start : right;
      for (let x = start; x <= end; x++)
        if (art.cells[bottom * art.n + x] !== ".") grid[bottom * art.n + x] = ink;
    }
    return portraitFrame(art, {
      ...frame,
      pixels: grid
        .flatMap((role, index) =>
          role === "."
            ? []
            : [{ x: (index % art.n) + art.pad, y: Math.floor(index / art.n) + art.pad, role }],
        )
        .concat(art.overflow || []),
    });
  });
}

export function blinkOffset(seed: string) {
  let hash = 2166136261;
  for (const letter of String(seed)) hash = Math.imul(hash ^ letter.charCodeAt(0), 16777619);
  return (hash >>> 0) % 2500;
}

// Scene objects sit in front of the same avatar used by the live controller.
export function scenePixelFrame(
  identity: PixelAvatarDefinition,
  art: PixelArtwork,
  action: PixelScene = "default",
  step = 3,
  closed = false,
) {
  const base = blinkPixelFrame(identity, art, closed);
  if (action === "default") return base;
  const foreground = actionPixelFrame(identity, art, action, step);
  const pixels = new Map(base.pixels.map((p) => [`${p.x}:${p.y}`, p]));
  for (const p of foreground.pixels) pixels.set(`${p.x}:${p.y}`, p);
  return {
    tile: art.tile,
    colors: { ...base.colors, ...foreground.colors },
    pixels: [...pixels.values()],
    ...(base.layers ? { layers: [...base.layers, { ...foreground, kind: "foreground" }] } : {}),
  };
}
