import type { PixelDetail } from "./types";
// User-directed, seed-local portrait edits. The imported atlas stays frozen.
export function refineSeededCells(
  identity: { seed: string },
  detail: PixelDetail,
  original: string[],
) {
  if (identity.seed !== "agent-2" || detail === 8) return original;
  const n = detail === 16 ? 16 : 14;
  const cells = [...original];
  // Sundae: one plain tapered cone, without drips or waffle speckles.
  // Keep the entire scoop, face and palette above this boundary untouched.
  const firstRow = detail === 16 ? 9 : 7;
  for (let y = firstRow; y < n; y++) {
    for (let x = 0; x < n; x++) {
      const i = y * n + x;
      if (![".", "O"].includes(cells[i])) cells[i] = "A";
    }
  }
  return cells;
}
