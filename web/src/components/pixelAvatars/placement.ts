import type { PixelArtwork, PixelAvatarDefinition, PixelFrame } from "./types";
// Start from the previous shared-height fit, then balance visible pixel area.
// Thin tips should not make the entire body look small. Sizing and centering
// are independent: retain the optical scale, then balance silhouette insets.
export const PRIMARY_PORTRAIT_HEIGHT = 0.64;
const PRIMARY_PORTRAIT_AREA = 0.35;
const PRIMARY_PORTRAIT_MARGIN = 0.09;

export function fitPrimaryPortrait(
  artwork: PixelArtwork,
  identity?: Pick<PixelAvatarDefinition, "seed">,
) {
  const pixels = artwork.cells
    .flatMap((role, i) =>
      role === "."
        ? []
        : [
            {
              x: (i % artwork.n) + artwork.pad,
              y: Math.floor(i / artwork.n) + artwork.pad,
            },
          ],
    )
    .concat(artwork.overflow || []);
  if (!pixels.length) return artwork;
  const left = Math.min(...pixels.map((p) => p.x)),
    right = Math.max(...pixels.map((p) => p.x)) + 1;
  const top = Math.min(...pixels.map((p) => p.y)),
    bottom = Math.max(...pixels.map((p) => p.y)) + 1;
  const centerX = pixels.reduce((sum, p) => sum + p.x + 0.5, 0) / pixels.length;
  const centerY = pixels.reduce((sum, p) => sum + p.y + 0.5, 0) / pixels.length;
  const base = (artwork.tile * PRIMARY_PORTRAIT_HEIGHT) / (bottom - top);
  const optical = artwork.tile * Math.sqrt(PRIMARY_PORTRAIT_AREA / pixels.length);
  // Keep corrections restrained: up to 20% larger or 12% smaller than before.
  const adjusted = Math.max(base * 0.88, Math.min(base * 1.2, optical));
  const extent = Math.max(centerX - left, right - centerX, centerY - top, bottom - centerY);
  // Preserve the accepted optical sizes, including their original safety cap.
  // Stella's portrait renders 6% smaller than the shared optical size.
  const correction = identity?.seed === "agent-52" ? 0.94 : 1;
  const scale =
    Math.min(adjusted, (artwork.tile * (0.5 - PRIMARY_PORTRAIT_MARGIN)) / extent) * correction;
  // Milo gets a small width-only adjustment; retain its accepted height.
  const widthScale = identity?.seed === "flat:capsule" ? 1.08 : 1;
  return {
    ...artwork,
    placement: {
      scale,
      ...(widthScale === 1 ? {} : { widthScale }),
      x: (artwork.tile - (left + right) * scale * widthScale) / 2,
      y: (artwork.tile - (top + bottom) * scale) / 2,
    },
  };
}

export function portraitTransform(artwork: Pick<PixelArtwork, "placement">) {
  const p = artwork.placement;
  if (!p) return undefined;
  const scale = p.widthScale ? `${p.scale * p.widthScale} ${p.scale}` : p.scale;
  return `translate(${p.x} ${p.y}) scale(${scale})`;
}

// Retain integer native pixels for transports, and the portrait's independent
// presentation transform. Foreground objects have their own unscaled layer.
export function portraitFrame(artwork: Pick<PixelArtwork, "placement">, frame: PixelFrame) {
  if (!artwork.placement) return frame;
  const { layers: _layers, ...plain } = frame;
  return {
    ...plain,
    layers: [
      {
        ...plain,
        kind: "portrait",
        transform: portraitTransform(artwork),
        placement: artwork.placement,
      },
    ],
  };
}
