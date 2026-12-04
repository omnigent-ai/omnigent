import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

import {
  SPACE_DESIGN_KIT_CSS,
  SPACE_KIT_CONTRAST_PAIRS,
  SPACE_THEME_TOKEN_NAMES,
  SPACE_THEME_TOKEN_SOURCES,
  readSpaceTheme,
  type SpaceThemeSource,
} from "./spaceDesignKit";

const WEB_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../../..");
const APP_CSS = readFileSync(resolve(WEB_ROOT, "src/index.css"), "utf8");
const PALETTE_CSS = readFileSync(resolve(WEB_ROOT, "src/themePalettes.generated.css"), "utf8");

type Mode = "light" | "dark";

/** The declarations of every top-level block with this selector, in source order. */
function declarationsOf(css: string, selector: string): [string, string][] {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\:]/g, "\\$&");
  const block = new RegExp(`^${escaped}\\s*\\{([^}]*)\\}`, "gm");
  const declarations: [string, string][] = [];
  const withoutComments = css.replace(/\/\*[\s\S]*?\*\//g, "");
  for (const match of withoutComments.matchAll(block)) {
    for (const part of match[1].split(";")) {
      const separator = part.indexOf(":");
      if (separator === -1) continue;
      const name = part.slice(0, separator).trim();
      if (name.startsWith("--")) declarations.push([name, part.slice(separator + 1).trim()]);
    }
  }
  return declarations;
}

/**
 * The app's variables for one scheme, in cascade order: index.css `:root`, index.css `.dark` (dark
 * only), then the palette rules that override them.
 */
function appVariables(mode: Mode): Map<string, string> {
  const layers: [string, string][] = [[APP_CSS, ":root"]];
  if (mode === "dark") layers.push([APP_CSS, ".dark"]);
  layers.push([
    PALETTE_CSS,
    mode === "light" ? ":root:not(.dark):not([data-theme])" : ".dark:not([data-theme])",
  ]);
  const variables = new Map<string, string>();
  for (const [css, selector] of layers) {
    for (const [name, value] of declarationsOf(css, selector)) variables.set(name, value);
  }
  return variables;
}

interface Rgba {
  r: number;
  g: number;
  b: number;
  a: number;
}

function resolveVariable(variables: Map<string, string>, name: string, depth = 0): Rgba {
  const value = variables.get(name);
  if (value === undefined) throw new Error(`${name} is not defined for this scheme`);
  return parseColor(value, variables, depth + 1);
}

function parseColor(value: string, variables: Map<string, string>, depth: number): Rgba {
  if (depth > 8) throw new Error(`variable cycle at ${value}`);
  const reference = /^var\((--[\w-]+)\)$/.exec(value);
  if (reference) return resolveVariable(variables, reference[1], depth);
  const hex = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(value);
  if (hex) {
    const digits = hex[1].length === 3 ? [...hex[1]].map((c) => c + c).join("") : hex[1];
    const [r, g, b] = [0, 2, 4].map((offset) => parseInt(digits.slice(offset, offset + 2), 16));
    return { r: r / 255, g: g / 255, b: b / 255, a: 1 };
  }
  const rgb = /^rgba?\((.*)\)$/.exec(value);
  if (rgb) {
    const parts = rgb[1].split(/[\s,/]+/).filter(Boolean);
    const channel = (part: string) =>
      part.endsWith("%") ? parseFloat(part) / 100 : parseFloat(part) / 255;
    const alpha =
      parts[3] === undefined ? 1 : parseFloat(parts[3]) / (parts[3].endsWith("%") ? 100 : 1);
    return { r: channel(parts[0]), g: channel(parts[1]), b: channel(parts[2]), a: alpha };
  }
  const oklch = /^oklch\((.*)\)$/.exec(value);
  if (oklch) {
    const [lightness, chroma, hue, alpha] = oklch[1]
      .split(/[\s/]+/)
      .filter(Boolean)
      .map(parseFloat);
    return { ...oklchToSrgb(lightness, chroma, hue), a: alpha ?? 1 };
  }
  throw new Error(`the contrast check cannot read ${value}`);
}

// OKLCH to sRGB (Björn Ottosson's matrices), clipped to the gamut.
function oklchToSrgb(lightness: number, chroma: number, hueDegrees: number) {
  const hue = (hueDegrees * Math.PI) / 180;
  const a = chroma * Math.cos(hue);
  const b = chroma * Math.sin(hue);
  const l = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3;
  const m = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3;
  const s = (lightness - 0.0894841775 * a - 1.291485548 * b) ** 3;
  const encode = (linear: number) => {
    const clipped = Math.min(Math.max(linear, 0), 1);
    return clipped <= 0.0031308 ? 12.92 * clipped : 1.055 * clipped ** (1 / 2.4) - 0.055;
  };
  return {
    r: encode(4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s),
    g: encode(-1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s),
    b: encode(-0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s),
    a: 1,
  };
}

/** The colour as the screen shows it over an opaque background. */
function over(foreground: Rgba, background: Rgba): Rgba {
  const mix = (f: number, b: number) => f * foreground.a + b * (1 - foreground.a);
  return {
    r: mix(foreground.r, background.r),
    g: mix(foreground.g, background.g),
    b: mix(foreground.b, background.b),
    a: 1,
  };
}

function relativeLuminance(color: Rgba): number {
  const linear = (channel: number) =>
    channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
  return 0.2126 * linear(color.r) + 0.7152 * linear(color.g) + 0.0722 * linear(color.b);
}

function contrastRatio(first: Rgba, second: Rgba): number {
  const [light, dark] = [relativeLuminance(first), relativeLuminance(second)].sort((a, b) => b - a);
  return (light + 0.05) / (dark + 0.05);
}

function fakeSource(options: {
  dark: boolean;
  variables?: Record<string, string>;
  fontFamily?: string;
  fontSize?: string;
}): SpaceThemeSource {
  const variables = options.variables ?? {};
  const root = {
    classList: { contains: (name: string) => (name === "dark" ? options.dark : false) },
  };
  const body = {};
  return {
    root,
    body,
    computed: (element) => ({
      getPropertyValue: (name: string) => (element === root ? (variables[name] ?? "") : ""),
      fontSize: element === root ? (options.fontSize ?? "14px") : "",
      fontFamily: element === body ? (options.fontFamily ?? "system-ui, sans-serif") : "",
    }),
  };
}

describe("readSpaceTheme", () => {
  it("takes each token from the app variable it names, in the scheme the page is in", () => {
    const theme = readSpaceTheme(
      fakeSource({
        dark: true,
        variables: {
          "--background": " #0e0b19 ",
          "--primary-cta": "#e8ecf0",
          "--radius": "0.5rem",
        },
        fontFamily: "Inter, sans-serif",
        fontSize: "14px",
      }),
    );
    expect(theme).toEqual({
      colorScheme: "dark",
      tokens: {
        "--omni-bg": "#0e0b19",
        "--omni-on-danger": "#0e0b19",
        "--omni-action": "#e8ecf0",
        "--omni-radius": "0.5rem",
        "--omni-font": "Inter, sans-serif",
        "--omni-ui-font-size": "14px",
      },
    });
  });

  it("leaves out a token whose app variable is empty, so the kit's fallback applies", () => {
    const theme = readSpaceTheme(fakeSource({ dark: false }));
    expect(theme.colorScheme).toBe("light");
    expect(theme.tokens).not.toHaveProperty("--omni-bg");
    expect(theme.tokens).toHaveProperty("--omni-font");
  });
});

describe("design kit", () => {
  it("declares a fallback for every token the host sends", () => {
    const fallbacks = declarationsOf(SPACE_DESIGN_KIT_CSS, ":root").map(([name]) => name);
    expect([...new Set(fallbacks)].sort()).toEqual([...SPACE_THEME_TOKEN_NAMES].sort());
  });

  it("names only app variables that exist in both schemes", () => {
    for (const mode of ["light", "dark"] as const) {
      const variables = appVariables(mode);
      for (const [token, appVariable] of Object.entries(SPACE_THEME_TOKEN_SOURCES)) {
        expect(variables.has(appVariable), `${token} <- ${appVariable} in ${mode}`).toBe(true);
      }
    }
  });

  it.each(["light", "dark"] as const)("meets the contrast each kit pair needs in %s", (mode) => {
    const variables = appVariables(mode);
    for (const pair of SPACE_KIT_CONTRAST_PAIRS) {
      const background = resolveVariable(variables, SPACE_THEME_TOKEN_SOURCES[pair.background]);
      const text = over(
        resolveVariable(variables, SPACE_THEME_TOKEN_SOURCES[pair.text]),
        background,
      );
      const ratio = contrastRatio(text, background);
      expect(
        ratio,
        `${pair.text} on ${pair.background} in ${mode} is ${ratio.toFixed(2)}`,
      ).toBeGreaterThanOrEqual(pair.minimum);
    }
  });
});
