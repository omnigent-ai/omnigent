import type { Pixel, PixelArtwork, PixelAvatarDefinition } from "./types";
// Crown-mounted pixel accessory. Use the live portrait fit, without resizing
// or repainting the avatar underneath it.
export const CHRISTMAS_COLORS = Object.freeze({
  _santaRed: "#D91F35",
  _santaShade: "#A9182D",
  _santaWhite: "#FFFCF8",
  _santaTrim: "#D5DEE2",
  _santaPomEdge: "#A5AEB9",
});

export function christmasPixelFrame(identity: PixelAvatarDefinition, art: PixelArtwork) {
  const points = art.cells
    .flatMap((role, i) =>
      role === "."
        ? []
        : [
            {
              x: (i % art.n) + art.pad,
              y: Math.floor(i / art.n) + art.pad,
            },
          ],
    )
    .concat(art.overflow || []);
  if (!points.length)
    return { tile: art.tile, colors: { ...identity.colors, ...CHRISTMAS_COLORS }, pixels: [] };
  const p = art.placement || { x: 0, y: 0, scale: 1 };
  const sx = p.scale * (p.widthScale ?? 1);
  const left = Math.min(...points.map((v) => v.x)) * sx + p.x;
  const right = (Math.max(...points.map((v) => v.x)) + 1) * sx + p.x;
  const top = Math.min(...points.map((v) => v.y)) * p.scale + p.y;
  const bottom = (Math.max(...points.map((v) => v.y)) + 1) * p.scale + p.y;
  const eyes = art.layers
    ? art.layers
        .filter((layer) => ["eye-left", "eye-right"].includes(layer.id))
        .flatMap((layer) =>
          layer.cells.flatMap((role, i) => (role === "." ? [] : [Math.floor(i / art.n) + art.pad])),
        )
    : art.cells.flatMap((role, i) => (role === "E" ? [Math.floor(i / art.n) + art.pad] : []));
  const eyeTop = eyes.length ? Math.min(...eyes) * p.scale + p.y : bottom;
  const width = Math.max(
    6,
    Math.min(Math.floor(art.tile * 0.64), Math.round((right - left) * 0.65)),
  );
  const brimHeight = art.tile >= 16 ? 2 : 1;
  const brimY = Math.max(
    3,
    Math.min(Math.round(top + (bottom - top) * 0.22), Math.floor(eyeTop) - brimHeight),
  );
  const capHeight = Math.min(brimY, Math.max(3, Math.round(width * 0.65)));
  const pomSize = art.tile >= 16 ? 4 : 3;
  const x = Math.max(
    1,
    Math.min(art.tile - width - pomSize + 1, Math.round((left + right - width) / 2)),
  );
  const y = brimY - capHeight,
    pixels = new Map<string, Pixel>();
  const put = (px: number, py: number, role: string) =>
    pixels.set(`${px}:${py}`, { x: px, y: py, role });
  // Rounded leaning crown with a drooping right tip. Broad color areas remain
  // legible at32px; no decorative texture or tiny stitches.
  for (let row = 0; row < capHeight; row++) {
    const t = row / (capHeight - 1);
    const start = Math.max(1, Math.round(width * 0.4 * (1 - t) ** 1.5));
    const end = Math.min(width - 2, Math.round(width * (0.6 + 0.25 * Math.sin((t * Math.PI) / 2))));
    for (let col = start; col <= end; col++)
      put(x + col, y + row, col === end && row > 0 ? "_santaShade" : "_santaRed");
  }
  for (let row = 0; row < brimHeight; row++) {
    const inset = 1;
    for (let col = inset; col < width - inset; col++)
      put(x + col, brimY + row, row ? "_santaTrim" : "_santaWhite");
  }
  const pomY = Math.max(y, brimY - pomSize);
  // The cap bends into a connected fluffy ball. Its darker silhouette keeps
  // the white center visible on light backgrounds, rather than a stray dot.
  for (let row = Math.max(y + 1, pomY); row <= pomY + 1; row++)
    put(x + width - 2, row, "_santaRed");
  const pom = pomSize === 4 ? [".ee.", "ewwe", "ewwe", ".ee."] : [".w.", "wwe", ".e."];
  pom.forEach((line, row) =>
    [...line].forEach((cell, col) => {
      if (cell !== ".")
        put(x + width - 1 + col, pomY + row, cell === "w" ? "_santaWhite" : "_santaPomEdge");
    }),
  );
  return {
    tile: art.tile,
    colors: { ...identity.colors, ...CHRISTMAS_COLORS },
    pixels: [...pixels.values()],
  };
}
