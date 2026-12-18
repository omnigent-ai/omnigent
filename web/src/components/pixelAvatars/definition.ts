import type { PixelAvatarDefinition, PixelDetail } from "./types";

export const PIXEL_DETAILS: readonly PixelDetail[] = Object.freeze([16, 12, 8]);
export const PIXEL_SIZES = Object.freeze([24, 32, 40, 48, 64, 96, 128]);

export function getArtwork(avatar: PixelAvatarDefinition, detail: PixelDetail = 16) {
  if (!PIXEL_DETAILS.includes(detail)) throw new RangeError("Pixel detail must be 16, 12 or 8.");
  const artwork = avatar?.frames?.[detail];
  if (!artwork) throw new TypeError("Use a pixel avatar definition with the requested detail.");
  return artwork;
}
