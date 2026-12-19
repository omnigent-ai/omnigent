import type { Pixel, SceneGrid } from "./types";
import { ENTERPRISE_OBJECTS, drawEnterpriseObject } from "./enterprise-objects";

// Draw at the final grid pitch. These geometries are shared by both avatar
// collections; owning-avatar palettes are applied by the activity sampler.
const geometry = new Map<string, Pixel[][]>();
export const ENTERPRISE_SCENES = Object.freeze([
  "thinking",
  "planning",
  "fetching-data",
  "analyzing",
  "writing",
  "designing",
  "testing",
  "waiting",
  "paused",
  "stopped",
  "processing",
]);

function drawing(art: SceneGrid, action: string, step: number) {
  if (ENTERPRISE_OBJECTS.includes(action)) return drawEnterpriseObject(art, action, step);
  const flat = Boolean(art.layers),
    base = flat ? "b" : "B",
    ink = flat ? "i" : "E";
  const outline = flat ? "o" : "O",
    light = flat ? "l" : "L";
  const limit = Math.floor(art.tile * 0.6);
  const w = action === "thinking" ? art.tile : action === "processing" ? limit - 2 : limit;
  const h = action === "thinking" ? Math.floor(art.tile * 0.6) : w;
  const pixels = new Map<string, Pixel>();
  const put = (inputX: number, inputY: number, role: string) => {
    const x = Math.round(inputX),
      y = Math.round(inputY);
    if (x >= 0 && y >= 0 && x < w && y < h) pixels.set(`${x}:${y}`, { x, y, role });
  };
  const rect = (role: string, x0: number, y0: number, x1: number, y1: number) => {
    for (let y = Math.round(y0); y <= Math.round(y1); y++)
      for (let x = Math.round(x0); x <= Math.round(x1); x++) put(x, y, role);
  };
  const circle = (role: string, cx: number, cy: number, radius: number) => {
    for (let y = 0; y < h; y++)
      for (let x = 0; x < w; x++) if (Math.hypot(x - cx, y - cy) <= radius) put(x, y, role);
  };
  const cx = (w - 1) / 2,
    cy = (h - 1) / 2;

  if (action === "thinking") {
    // A single broad rounded cloud reaches the tile's upper-right corner.
    // Paired square dots sit exactly at its center, excluding the quiet tail.
    let bodyH = h - 3;
    if (bodyH % 2) bodyH--;
    const inside = (x: number, y: number) => {
      if (y < 0 || y >= bodyH) return false;
      const inset =
        y === 0 || y === bodyH - 1 ? (w >= 16 ? 3 : 2) : y === 1 || y === bodyH - 2 ? 1 : 0;
      return x >= inset && x < w - inset;
    };
    for (let y = 0; y < bodyH; y++)
      for (let x = 0; x < w; x++) {
        if (!inside(x, y)) continue;
        const rim = [
          [1, 0],
          [-1, 0],
          [0, 1],
          [0, -1],
        ].some(([dx, dy]) => !inside(x + dx, y + dy));
        put(x, y, rim ? outline : "_paper");
      }
    const spacing = w >= 16 ? 4 : 3,
      span = spacing * 2 + 2;
    const start = (w - span) / 2,
      row = (bodyH - 2) / 2;
    for (let i = 0; i < 3; i++)
      rect(
        i === Math.floor(step / 2) % 3 ? ink : base,
        start + i * spacing,
        row,
        start + i * spacing + 1,
        row + 1,
      );
    put(3, bodyH + 1, outline);
    put(1, bodyH + 2, outline);
  } else if (action === "waiting") {
    // Keep the compact stepped question, with a two-cell stroke on the fine
    // grid. Center its complete bounds within the panel, excluding the tail.
    const glyph =
      w >= 10
        ? ["###.", "..##", ".##.", ".##.", "....", ".##."]
        : ["##.", "..#", ".#.", "...", ".#."];
    const panelH = Math.max(h - 2, glyph.length + 2);
    rect(outline, 0, 0, w - 1, panelH - 1);
    rect("_paper", 1, 1, w - 2, panelH - 2);
    if (panelH + 1 < h) {
      put(2, panelH, outline);
      put(1, panelH + 1, outline);
    }
    const x = Math.floor((w - glyph[0].length) / 2),
      y = Math.floor((panelH - glyph.length) / 2);
    glyph.forEach((row, dy) =>
      [...row].forEach((cell, dx) => {
        if (cell === "#") put(x + dx, y + dy, step < 4 ? ink : outline);
      }),
    );
  } else if (action === "processing") {
    const radius = Math.min(cx, cy) + 0.2;
    circle("_paper", cx, cy, radius);
    for (let y = 0; y < h; y++)
      for (let x = 0; x < w; x++) {
        const r = Math.hypot(x - cx, y - cy);
        if (r < radius * 0.37 || r > radius * 0.77) continue;
        const sector = Math.floor((Math.atan2(y - cy, x - cx) + Math.PI * 2) / (Math.PI / 4)) % 8;
        const phase = (sector - step + 8) % 8;
        if (phase >= 2) put(x, y, phase === 2 ? light : phase === 3 ? base : outline);
      }
  }
  return [...pixels.values()];
}

export function enterpriseScenePixels(art: SceneGrid, action: string, step: number) {
  const key = `${art.n}:${art.pad}:${art.tile}:${Boolean(art.layers)}:${action}`;
  if (!geometry.has(key)) {
    const frames = Array.from({ length: 8 }, (_, phase) => drawing(art, action, phase));
    const all = frames.flat();
    if (!all.length) throw new RangeError(`Unknown enterprise scene: ${action}`);
    const right = Math.max(...all.map((p) => p.x)) + 1,
      bottom = Math.max(...all.map((p) => p.y)) + 1;
    const dx = action === "thinking" ? art.tile - right : art.tile - art.pad - right;
    const dy = action === "thinking" ? 0 : art.tile - art.pad - bottom;
    geometry.set(
      key,
      frames.map((frame) => frame.map((p) => ({ ...p, x: p.x + dx, y: p.y + dy }))),
    );
  }
  return geometry.get(key)![step];
}
