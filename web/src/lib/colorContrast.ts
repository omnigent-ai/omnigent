// Colour helpers for WCAG contrast checks in tests. They parse the colour forms the app's CSS uses,
// composite a translucent colour over an opaque one, and compute contrast ratios.

/** Red, green and blue, each 0–255. */
export type Rgb = [number, number, number];

export interface ParsedColor {
  rgb: Rgb;
  alpha: number;
}

/** Parses `#rgb`, `#rrggbb`, `rgb()`/`rgba()` (comma or space syntax) and `oklch()`. */
export function parseColor(value: string): ParsedColor {
  const hex = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(value);
  if (hex) {
    const digits = hex[1].length === 3 ? [...hex[1]].map((c) => c + c).join("") : hex[1];
    const rgb = [0, 2, 4].map((offset) => Number.parseInt(digits.slice(offset, offset + 2), 16));
    return { rgb: rgb as Rgb, alpha: 1 };
  }
  const rgb = /^rgba?\((.*)\)$/.exec(value);
  if (rgb) {
    const parts = rgb[1].split(/[\s,/]+/).filter(Boolean);
    const channel = (part: string) =>
      part.endsWith("%") ? (Number.parseFloat(part) / 100) * 255 : Number.parseFloat(part);
    const alpha =
      parts[3] === undefined ? 1 : Number.parseFloat(parts[3]) / (parts[3].endsWith("%") ? 100 : 1);
    return { rgb: [channel(parts[0]), channel(parts[1]), channel(parts[2])], alpha };
  }
  const oklch = /^oklch\((.*)\)$/.exec(value);
  if (oklch) {
    const [lightness, chroma, hue, alpha] = oklch[1]
      .split(/[\s/]+/)
      .filter(Boolean)
      .map(Number.parseFloat);
    return { rgb: oklchToRgb(lightness, chroma, hue), alpha: alpha ?? 1 };
  }
  throw new Error(`unsupported color: ${value}`);
}

// OKLCH to sRGB (Björn Ottosson's matrices), clipped to the gamut.
function oklchToRgb(lightness: number, chroma: number, hueDegrees: number): Rgb {
  const hue = (hueDegrees * Math.PI) / 180;
  const a = chroma * Math.cos(hue);
  const b = chroma * Math.sin(hue);
  const l = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3;
  const m = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3;
  const s = (lightness - 0.0894841775 * a - 1.291485548 * b) ** 3;
  const encode = (linear: number) => {
    const clipped = Math.min(Math.max(linear, 0), 1);
    const gamma = clipped <= 0.0031308 ? 12.92 * clipped : 1.055 * clipped ** (1 / 2.4) - 0.055;
    return gamma * 255;
  };
  return [
    encode(4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s),
    encode(-1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s),
    encode(-0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s),
  ];
}

/** The colour as it is painted when `top` is drawn over an opaque `under`. */
export function composite(top: ParsedColor, under: Rgb): Rgb {
  return under.map((channel, index) => channel + (top.rgb[index] - channel) * top.alpha) as Rgb;
}

/** A 0–255 sRGB channel as linear light. */
export function linearChannel(channel: number): number {
  const value = channel / 255;
  return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
}

export function relativeLuminance([red, green, blue]: Rgb): number {
  return 0.2126 * linearChannel(red) + 0.7152 * linearChannel(green) + 0.0722 * linearChannel(blue);
}

/** WCAG contrast ratio between two opaque colours, from 1 to 21. */
export function contrastRatio(first: Rgb, second: Rgb): number {
  const [high, low] = [relativeLuminance(first), relativeLuminance(second)].sort((a, b) => b - a);
  return (high + 0.05) / (low + 0.05);
}
