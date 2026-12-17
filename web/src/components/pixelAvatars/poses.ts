import type {
  Pixel,
  SceneGrid,
  PixelAvatarDefinition,
  PixelFrame,
  PixelFrameLayer,
  PixelTransition,
  PixelTransitionPlan,
} from "./types";
// Pure, whole-pixel action artwork shared by live transitions and exports.
import { portraitFrame } from "./placement";

const readings = new WeakMap<
  SceneGrid,
  WeakMap<PixelAvatarDefinition["colors"], Map<number, PixelFrame>>
>();
export const READING_COLORS = Object.freeze({
  _paper: "#FFF5DF",
  _crease: "#DFCFB1",
  _line: "#97836A",
  _gold: "#EAAF3D",
  _success: "#64B987",
});

export function defaultPixelFrame(identity: PixelAvatarDefinition, art: SceneGrid) {
  return portraitFrame(art, {
    tile: art.tile,
    colors: { ...identity.colors, ...READING_COLORS },
    pixels: art.cells
      .flatMap((role, index) =>
        role === "."
          ? []
          : [{ x: (index % art.n) + art.pad, y: Math.floor(index / art.n) + art.pad, role }],
      )
      .concat(art.overflow || []),
  });
}

export function readingPixelFrame(identity: PixelAvatarDefinition, art: SceneGrid, phase = 0) {
  let palettes = readings.get(art);
  if (!palettes) readings.set(art, (palettes = new WeakMap()));
  let frames = palettes.get(identity.colors);
  if (!frames) palettes.set(identity.colors, (frames = new Map()));
  const step = ((Math.floor(phase) % 8) + 8) % 8;
  if (frames.has(step)) return frames.get(step)!;
  const initial = defaultPixelFrame(identity, art),
    pixels = new Map<string, Pixel>();
  const outline = art.layers ? "o" : "O";
  const limit = Math.min(art.n, Math.floor(art.tile * 0.6));
  const height = limit - 1,
    width = Math.round((height * 12) / 13);
  const left = art.tile - art.pad - width,
    top = art.tile - art.pad - height;
  const put = (x: number, y: number, role: string) => pixels.set(`${x}:${y}`, { x, y, role });
  // Draw at the final pixel pitch: resampling must not merge or shift text rows.
  for (let y = 0; y < height; y++)
    for (let x = 0; x < width; x++) {
      const border = x === 0 || x === width - 1 || y === 0 || y === height - 1;
      put(left + x, top + y, border ? outline : "_paper");
    }
  const count = height >= 8 ? 3 : 2,
    spacing = 2;
  const first = Math.round((height - 1 - (count - 1) * spacing) / 2);
  const active = Math.floor((step * count) / 8),
    inset = width >= 8 ? 2 : 1;
  for (let line = 0; line < count; line++)
    for (let x = inset; x < width - inset; x++) {
      put(left + x, top + first + line * spacing, line === active ? outline : "_line");
    }
  const reading = { tile: art.tile, colors: initial.colors, pixels: [...pixels.values()], initial };
  frames.set(step, reading);
  return reading;
}

export function pixelFramePaths(frame: PixelFrame) {
  const cells = Array(frame.tile * frame.tile).fill("."),
    paths: Record<string, string> = {};
  for (const { x, y, role } of frame.pixels) cells[y * frame.tile + x] = role;
  for (let y = 0; y < frame.tile; y++)
    for (let x = 0; x < frame.tile;) {
      const role = cells[y * frame.tile + x],
        start = x;
      while (x < frame.tile && cells[y * frame.tile + x] === role) x++;
      if (role !== ".")
        paths[role] = (paths[role] || "") + `M${start} ${y}h${x - start}v1h-${x - start}Z`;
    }
  return paths;
}

export function transitionPixelFrame(
  scene: PixelTransitionPlan,
  progress: number,
  style: PixelTransition = "dissolve",
) {
  const frame = transitionFramePixels(scene, progress, style);
  if (progress <= 0 || progress >= 1 || (!scene.layers && !scene.initial.layers)) return frame;
  const before = scene.initial.layers || [],
    after = scene.layers || [];
  const empty = { tile: scene.tile, colors: frame.colors, pixels: [] };
  return {
    ...frame,
    layers: ["portrait", "foreground"]
      .map((kind) => {
        const source = before.find((layer) => layer.kind === kind),
          target = after.find((layer) => layer.kind === kind);
        if (!source && !target) return null;
        return {
          ...(target || source),
          ...transitionFramePixels(
            { ...(target || empty), initial: source || empty },
            progress,
            style,
          ),
          kind,
        };
      })
      .filter(Boolean) as PixelFrameLayer[],
  };
}

function transitionFramePixels(
  scene: PixelTransitionPlan,
  progress: number,
  style: PixelTransition,
) {
  if (progress <= 0) return scene.initial;
  if (progress >= 1) return scene;
  const pixels = new Map<string, Pixel>();
  const colors = { ...scene.initial.colors, ...scene.colors };
  // Separate departures and arrivals, with a clear beat between them. There is
  // no pixel correspondence between an avatar silhouette and an incoming prop.
  const beam = style === "beam";
  const arriving = progress > 0.54;
  if (progress >= 0.46 && !arriving) return { tile: scene.tile, colors, pixels: [] };
  const frame = arriving ? scene : scene.initial;
  const time = arriving ? (progress - 0.54) / 0.46 : progress / 0.46;
  const put = (x: number, y: number, role: string) => {
    if (x >= 0 && x < scene.tile && y >= 0 && y < scene.tile)
      pixels.set(`${x}:${y}`, { x, y, role });
  };
  for (const { x, y, role } of frame.pixels) {
    const noise = ((Math.imul(x + 1, 374761393) ^ Math.imul(y + 1, 668265263)) >>> 0) / 4294967296;
    const row = y / Math.max(1, scene.tile - 1);
    const delay = beam ? (arriving ? row : 1 - row) * 0.5 + noise * 0.16 : noise * 0.66;
    const local = Math.max(0, Math.min(1, (time - delay) / 0.34));
    if (arriving ? local === 0 || local < noise * 0.75 : local >= 1 || local > 0.25 + noise * 0.75)
      continue;
    const movement = arriving ? 1 - local : local;
    const travel = Math.round(
      movement * (beam ? Math.max(3, scene.tile * 0.35) : Math.max(2, scene.tile * 0.14)),
    );
    const scatter = beam ? 0 : Math.round(movement * (1 + noise * 2)) * ((x + y) % 2 ? 1 : -1);
    put(x + scatter, y - travel, role);
    // Sparse two-cell streaks, rather than translucent ghosts or a solid scanline.
    if (beam && local > 0 && local < 1 && noise < 0.18) put(x, y - travel - 1, role);
  }
  return { tile: scene.tile, colors, pixels: [...pixels.values()] };
}
