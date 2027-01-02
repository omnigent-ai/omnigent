import type { PixelArtwork, PixelAvatarDefinition, PixelBackgroundOptions } from "./types";
/** Resolve tile-only styling in native SVG grid units, shared by React and exports. */
export function pixelBackground(
  identity: PixelAvatarDefinition,
  artwork: PixelArtwork,
  {
    backgroundColor = identity.background,
    backgroundOpacity = 1,
    backgroundRadius = Math.floor(artwork.n / 4),
  }: PixelBackgroundOptions = {},
) {
  if (!Number.isFinite(backgroundOpacity) || !Number.isFinite(backgroundRadius)) {
    throw new TypeError("Pixel backgroundOpacity and backgroundRadius must be finite numbers.");
  }
  return {
    color: backgroundColor,
    opacity: Math.max(0, Math.min(1, backgroundOpacity)),
    radius: Math.max(0, Math.min(artwork.tile / 2, backgroundRadius)),
  };
}
