// Operator palette from `branding.theme`: validated, registered at runtime and
// cached so a returning visitor gets it before `/v1/info` answers.
import {
  PALETTE_TOKEN_CSS_NAMES,
  paletteTokens,
  REQUIRED_PALETTE_TOKENS,
  setBrandPalette,
  themeSelections,
  type PaletteMeta,
  type PaletteSwatch,
  type PaletteTokens,
} from "./themePalette";
import { paletteCssRule, paletteSelector } from "./themePaletteCss";

const CACHE_KEY = "omnigent:brand-theme";
const STYLE_ELEMENT_ID = "omnigent-brand-palette";
const ID_PATTERN = /^[a-z][a-z0-9-]{0,31}$/;
// Plain color / gradient / var() syntax only, so a value can't leave its declaration.
const SAFE_VALUE = /^[A-Za-z0-9#%(),.\s/+-]{1,300}$/;
const FORBIDDEN_FRAGMENTS = ["url(", "/*", "image(", "expression("];

/** Token map for one mode, keyed like `PaletteTokens`. */
export type BrandThemeTokens = Partial<Record<keyof PaletteTokens, string>>;

export interface BrandTheme {
  id: string;
  label: string;
  blurb: string;
  /** Initial palette for visitors who have not chosen one. */
  default: boolean;
  light: BrandThemeTokens;
  dark: BrandThemeTokens;
}

function parseMode(raw: unknown): BrandThemeTokens | null {
  if (raw === null || typeof raw !== "object") return null;
  const source = raw as Record<string, unknown>;
  const tokens: BrandThemeTokens = {};
  for (const key of Object.keys(PALETTE_TOKEN_CSS_NAMES) as (keyof PaletteTokens)[]) {
    const value = source[key];
    if (value === undefined) continue;
    if (
      typeof value !== "string" ||
      !SAFE_VALUE.test(value) ||
      FORBIDDEN_FRAGMENTS.some((fragment) => value.toLowerCase().includes(fragment))
    ) {
      return null;
    }
    tokens[key] = value.trim();
  }
  return REQUIRED_PALETTE_TOKENS.every((key) => tokens[key] !== undefined) ? tokens : null;
}

/** Validates a `branding.theme` payload; unknown tokens are dropped, anything unsafe rejects it. */
export function parseBrandTheme(raw: unknown): BrandTheme | null {
  const theme = validateBrandTheme(raw);
  if (!theme && raw !== null && raw !== undefined) {
    console.warn("branding.theme is invalid and was ignored");
  }
  return theme;
}

function validateBrandTheme(raw: unknown): BrandTheme | null {
  if (raw === null || typeof raw !== "object") return null;
  const value = raw as Record<string, unknown>;
  const { id, label, blurb } = value;
  if (typeof id !== "string" || !ID_PATTERN.test(id) || themeSelections.some((s) => s === id)) {
    return null;
  }
  if (typeof label !== "string" || label.trim() === "" || label.length > 40) return null;
  const light = parseMode(value.light);
  const dark = parseMode(value.dark);
  if (!light || !dark) return null;
  return {
    id,
    label: label.trim(),
    blurb: typeof blurb === "string" ? blurb.slice(0, 120) : "",
    default: value.default === true,
    light,
    dark,
  };
}

function swatchFor(tokens: PaletteTokens): PaletteSwatch {
  return {
    bg: tokens.background,
    card: tokens.cardSolid,
    accent: tokens.primary,
    border: tokens.border,
    text: tokens.foreground,
  };
}

function paletteMeta(theme: BrandTheme): PaletteMeta {
  // parseMode guarantees the required tokens, which `paletteTokens` fills out.
  const light = paletteTokens(theme.light as Parameters<typeof paletteTokens>[0]);
  const dark = paletteTokens(theme.dark as Parameters<typeof paletteTokens>[0]);
  return {
    id: theme.id,
    label: theme.label,
    blurb: theme.blurb,
    light: swatchFor(light),
    dark: swatchFor(dark),
    tokens: { light, dark },
  };
}

function brandStyleElement(): HTMLStyleElement | null {
  if (typeof document === "undefined") return null;
  let element = document.getElementById(STYLE_ELEMENT_ID) as HTMLStyleElement | null;
  if (!element) {
    element = document.createElement("style");
    element.id = STYLE_ELEMENT_ID;
    document.head.appendChild(element);
  }
  return element;
}

/**
 * Registers the operator palette and injects its CSS, or removes both for null.
 * The light rule also targets the embed's `.omnigent-app` scope root, which the
 * build-time scoping of the generated stylesheet does not reach.
 */
export function registerBrandTheme(theme: BrandTheme | null): void {
  if (!theme) {
    setBrandPalette(null);
    if (typeof document !== "undefined") document.getElementById(STYLE_ELEMENT_ID)?.remove();
    return;
  }
  const meta = paletteMeta(theme);
  setBrandPalette({ meta, isDefault: theme.default });
  const lightSelector = [
    paletteSelector(theme.id, "light"),
    `.omnigent-app:not(.dark)[data-theme="${theme.id}"]`,
  ].join(", ");
  const element = brandStyleElement();
  if (element) {
    element.textContent = [
      paletteCssRule(meta, "light", lightSelector),
      paletteCssRule(meta, "dark"),
    ].join("\n");
  }
}

export function readCachedBrandTheme(): BrandTheme | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.localStorage.getItem(CACHE_KEY);
    return raw ? parseBrandTheme(JSON.parse(raw)) : null;
  } catch {
    return null;
  }
}

function writeCachedBrandTheme(theme: BrandTheme | null): void {
  if (typeof window === "undefined") return;
  try {
    if (theme) window.localStorage.setItem(CACHE_KEY, JSON.stringify(theme));
    else window.localStorage.removeItem(CACHE_KEY);
  } catch {
    // A failed cache write only costs a possible flash on the next load.
  }
}

/** Registers the palette from the cache; call before the first palette read at boot. */
export function registerCachedBrandTheme(): void {
  registerBrandTheme(readCachedBrandTheme());
}

/** Registers the server's palette (or none) and refreshes the cache for the next boot. */
export function syncBrandTheme(theme: BrandTheme | null): void {
  registerBrandTheme(theme);
  writeCachedBrandTheme(theme);
}
