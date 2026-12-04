// Persisted, app-global color-palette preference.
//
// The web UI has two independent appearance axes:
//
//   1. MODE  — light / dark / system, owned by next-themes (toggles the
//      `.dark` class on <html>; see components/theme/ThemeProvider.tsx).
//   2. PALETTE — the color scheme (Omni pink, GitHub, Vercel, …), owned here.
//
// A palette is applied as a `data-theme` attribute on <html>, so it composes
// with the mode class: `:root:not(.dark)[data-theme="github"]` is GitHub-light
// and `.dark[data-theme="github"]` is GitHub-dark. The default "omni" palette
// carries no data attribute, so selecting it restores the brand look. Everything
// is expressed through the existing CSS custom properties (--background,
// --primary, --sidebar, …), so a palette re-skins the whole app without any
// component knowing a theme changed.
//
// Mirrors lib/uiFontPreferences.ts: a read/write pair backed by localStorage
// plus a single `apply*` function that owns the DOM side-effect, called at boot
// (main.tsx) before first paint and on every change (Appearance settings).

// `.ts` extension (not extensionless like the app's other imports): this module
// is also loaded directly by the `generate-theme-palettes.mjs` node script,
// whose ESM resolver can't do extensionless resolution. tsconfig has
// `allowImportingTsExtensions`, and Vite resolves it the same either way.
import { getThemeRoots } from "./host.ts";

export const STORAGE_KEY = "omnigent:ui-theme-palette";

/** Selectable color palettes. The first entry is the default (brand) look. */
export const themePalettes = [
  "omni",
  "dracula",
  "github",
  "catppuccin",
  "gruvbox",
  "solarized",
  "nord",
] as const;

export type ThemePalette = (typeof themePalettes)[number];

/** Built-in palettes plus the user's derived custom configuration. */
export const themeSelections = [...themePalettes, "custom"] as const;

/** A built-in id, `"custom"`, or the id of the palette registered from `branding.theme`. */
export type ThemeSelection = string;

/** Default palette: the Omni brand tokens already defined in `:root` / `.dark`. */
export const DEFAULT_PALETTE: ThemePalette = "omni";

/** A few representative colors used to render a palette's preview swatch. */
export interface PaletteSwatch {
  /** Page canvas (behind the cards). */
  bg: string;
  /** Card / panel surface floating on the canvas. */
  card: string;
  /** Primary action / brand accent for this palette. */
  accent: string;
  /** Card border / divider. */
  border: string;
  /** Body text on the card. */
  text: string;
}

export interface PaletteTokens {
  background: string;
  foreground: string;
  card: string;
  cardSolid: string;
  cardForeground: string;
  tray: string;
  popover: string;
  popoverForeground: string;
  primary: string;
  link: string;
  primaryForeground: string;
  selectionBackground: string;
  selectionForeground: string;
  codeSelection: string;
  secondary: string;
  secondaryForeground: string;
  muted: string;
  mutedForeground: string;
  codeBackground: string;
  accent: string;
  accentForeground: string;
  border: string;
  borderStrong: string;
  buttonBorder: string;
  input: string;
  ring: string;
  brandAccent: string;
  sidebar: string;
  sidebarForeground: string;
  sidebarPrimary: string;
  sidebarPrimaryForeground: string;
  sidebarAccent: string;
  sidebarAccentForeground: string;
  sidebarBorder: string;
  sidebarRing: string;
  sidebarActive: string;
  sidebarActiveForeground: string;
  sidebarBackground: string;
  shellBackground: string;
}

export const PALETTE_TOKEN_CSS_NAMES = {
  background: "background",
  foreground: "foreground",
  card: "card",
  cardSolid: "card-solid",
  cardForeground: "card-foreground",
  tray: "tray",
  popover: "popover",
  popoverForeground: "popover-foreground",
  primary: "primary",
  link: "link",
  primaryForeground: "primary-foreground",
  selectionBackground: "selection-background",
  selectionForeground: "selection-foreground",
  codeSelection: "code-selection",
  secondary: "secondary",
  secondaryForeground: "secondary-foreground",
  muted: "muted",
  mutedForeground: "muted-foreground",
  codeBackground: "code-bg",
  accent: "accent",
  accentForeground: "accent-foreground",
  border: "border",
  borderStrong: "border-strong",
  buttonBorder: "button-border",
  input: "input",
  ring: "ring",
  brandAccent: "brand-accent",
  sidebar: "sidebar",
  sidebarForeground: "sidebar-foreground",
  sidebarPrimary: "sidebar-primary",
  sidebarPrimaryForeground: "sidebar-primary-foreground",
  sidebarAccent: "sidebar-accent",
  sidebarAccentForeground: "sidebar-accent-foreground",
  sidebarBorder: "sidebar-border",
  sidebarRing: "sidebar-ring",
  sidebarActive: "sidebar-active",
  sidebarActiveForeground: "sidebar-active-foreground",
  sidebarBackground: "sidebar-background",
  shellBackground: "shell-background",
} as const satisfies Record<keyof PaletteTokens, string>;

/** Tokens a `branding.theme` mode must supply; `paletteTokens` derives the rest. */
export const REQUIRED_PALETTE_TOKENS = [
  "background",
  "foreground",
  "card",
  "cardSolid",
  "primary",
  "primaryForeground",
  "selectionBackground",
  "secondary",
  "muted",
  "mutedForeground",
  "codeBackground",
  "accent",
  "accentForeground",
  "border",
  "borderStrong",
  "ring",
  "sidebar",
  "shellBackground",
] as const satisfies readonly (keyof PaletteTokens)[];

type PaletteTokenInput = Pick<PaletteTokens, (typeof REQUIRED_PALETTE_TOKENS)[number]> &
  Partial<PaletteTokens>;

export function paletteTokens(tokens: PaletteTokenInput): PaletteTokens {
  return {
    // Selection is a translucent wash of the palette's accent under the page
    // foreground, never an opaque block. Dark alphas are tuned per accent: a
    // saturated one reads heavy at low alpha, a pastel needs more; light
    // variants use the lightest alpha that stays visible.
    selectionForeground: tokens.foreground,
    // The code viewer paints its selection under the text; palettes whose text wash
    // is too faint there, or too heavy over syntax colours, tune it for code.
    codeSelection: tokens.selectionBackground,
    cardForeground: tokens.foreground,
    tray: tokens.card,
    popover: tokens.cardSolid,
    popoverForeground: tokens.foreground,
    secondaryForeground: tokens.foreground,
    buttonBorder: tokens.border,
    input: tokens.border,
    brandAccent: tokens.ring,
    sidebarForeground: tokens.foreground,
    sidebarPrimary: tokens.ring,
    sidebarPrimaryForeground: tokens.primaryForeground,
    sidebarAccent: tokens.accent,
    sidebarAccentForeground: tokens.accentForeground,
    sidebarBorder: tokens.border,
    sidebarRing: tokens.ring,
    sidebarActive: "color-mix(in srgb, var(--primary) 12%, transparent)",
    sidebarActiveForeground: "var(--primary)",
    sidebarBackground: "var(--sidebar)",
    link: tokens.ring,
    ...tokens,
  };
}

export interface PaletteMeta {
  id: string;
  /** Display name shown under the swatch. */
  label: string;
  /** One-line description of the palette's character. */
  blurb: string;
  /** Swatch colors for the light rendering of this palette. */
  light: PaletteSwatch;
  /** Swatch colors for the dark rendering of this palette. */
  dark: PaletteSwatch;
  tokens: {
    light: PaletteTokens;
    dark: PaletteTokens;
  };
}

// Swatch colors are a hand-picked summary used for mini-previews.
export const PALETTES: readonly PaletteMeta[] = [
  {
    id: "omni",
    label: "Omnigent",
    blurb: "The signature pink brand look.",
    light: {
      bg: "#fdf7fb",
      card: "#ffffff",
      accent: "#df3c85",
      border: "#e8ecf0",
      text: "#11171c",
    },
    dark: { bg: "#160e24", card: "#28223a", accent: "#df3c85", border: "#2a2440", text: "#f4f5f7" },
    tokens: {
      light: paletteTokens({
        background: "#ffffff",
        foreground: "#27272a",
        card: "#ffffff",
        cardSolid: "#ffffff",
        popoverForeground: "#11171c",
        primary: "#df3c85",
        link: "#c42f70",
        primaryForeground: "#ffffff",
        selectionBackground: "rgba(223, 60, 133, 0.1)",
        codeSelection: "rgba(223, 60, 133, 0.2)",
        selectionForeground: "#651249",
        secondary: "#eceef1",
        muted: "#0000000f",
        mutedForeground: "#71717a",
        codeBackground: "#0000000f",
        accent: "#f2f1f2",
        accentForeground: "#27272a",
        border: "#e4e4e7",
        borderStrong: "#a1a1aa",
        buttonBorder: "#d6d6d6",
        ring: "#11171c",
        brandAccent: "#df3c85",
        sidebar: "#f9f9f9",
        sidebarPrimary: "var(--link)",
        sidebarRing: "var(--ring)",
        shellBackground: "var(--background)",
      }),
      dark: paletteTokens({
        background: "#0e0b19",
        foreground: "#f5f5f4",
        card: "rgba(31, 39, 45, 0.6)",
        cardSolid: "#181f25",
        popover: "rgba(26, 33, 41, 0.8)",
        primary: "#df3c85",
        link: "#e65a9c",
        primaryForeground: "#11171c",
        // pink-300 rather than the sidebar's pink-400 so selected text stays
        // >= 4.5:1 over the tinted code and muted surfaces.
        selectionBackground: "rgba(223, 60, 133, 0.15)",
        codeSelection: "rgba(223, 60, 133, 0.25)",
        selectionForeground: "#f9a8d4",
        secondary: "#1f272d",
        secondaryForeground: "#e8ecf0",
        muted: "rgb(255 255 255 / 12%)",
        mutedForeground: "rgb(245 245 244 / 56%)",
        codeBackground: "oklch(0.38 0.005 240)",
        accent: "#28262e",
        accentForeground: "#f5f5f4",
        border: "oklch(0.28 0.005 240)",
        borderStrong: "#a1a1aa",
        buttonBorder: "#d6d6d6",
        input: "rgb(255 255 255 / 15%)",
        ring: "#e8ecf0",
        brandAccent: "#df3c85",
        sidebar: "#0e0b19",
        sidebarPrimary: "var(--link)",
        sidebarPrimaryForeground: "oklch(0.12 0.004 240)",
        sidebarAccent: "oklch(0.245 0.005 240)",
        sidebarAccentForeground: "oklch(0.965 0.003 240)",
        sidebarBorder: "oklch(0.28 0.005 240)",
        sidebarRing: "oklch(0.92 0.003 240 / 0.4)",
        sidebarBackground:
          "linear-gradient(transparent 35%, rgba(92, 48, 108, 0.2)), linear-gradient(135deg, rgba(255, 255, 255, 0.04), transparent 60%)",
        shellBackground: "var(--background)",
      }),
    },
  },
  {
    id: "dracula",
    label: "Dracula",
    blurb: "Moody purple with a pink pop.",
    light: {
      bg: "#f7f5fd",
      card: "#ffffff",
      accent: "#7c3aed",
      border: "#e6e0f2",
      text: "#1e1a2b",
    },
    dark: { bg: "#282a36", card: "#343746", accent: "#bd93f9", border: "#44475a", text: "#f8f8f2" },
    tokens: {
      light: paletteTokens({
        background: "#f7f5fd",
        selectionBackground: "rgba(124, 58, 237, 0.15)",
        foreground: "#1e1a2b",
        card: "#ffffff",
        cardSolid: "#ffffff",
        primary: "#7c3aed",
        primaryForeground: "#ffffff",
        secondary: "#efeaf9",
        muted: "#efeaf9",
        mutedForeground: "#6b6786",
        codeBackground: "#efeaf9",
        accent: "#f3e8ff",
        accentForeground: "#6b21a8",
        border: "#e6e0f2",
        borderStrong: "#b6abd6",
        ring: "#7c3aed",
        brandAccent: "#d6409f",
        sidebar: "#f3f0fa",
        shellBackground: "linear-gradient(160deg, #faf8ff 0%, #f5f1fd 50%, #f3eefb 100%)",
      }),
      dark: paletteTokens({
        background: "#282a36",
        selectionBackground: "rgba(189, 147, 249, 0.33)",
        codeSelection: "rgba(189, 147, 249, 0.26)",
        foreground: "#f8f8f2",
        card: "rgba(68, 71, 90, 0.5)",
        cardSolid: "#343746",
        popover: "rgba(33, 34, 44, 0.92)",
        primary: "#bd93f9",
        link: "#be95f9",
        primaryForeground: "#282a36",
        secondary: "#343746",
        muted: "#3b3d4d",
        mutedForeground: "#b3b8d4",
        codeBackground: "#21222c",
        accent: "#3b304f",
        accentForeground: "#ff79c6",
        border: "#44475a",
        borderStrong: "#5a5d75",
        ring: "#bd93f9",
        brandAccent: "#ff79c6",
        sidebar: "rgba(33, 34, 44, 0.8)",
        shellBackground: "var(--background)",
      }),
    },
  },
  {
    id: "github",
    label: "GitHub",
    blurb: "Clean neutrals with a signal blue.",
    light: {
      bg: "#f6f8fa",
      card: "#ffffff",
      accent: "#0969da",
      border: "#d1d9e0",
      text: "#1f2328",
    },
    dark: { bg: "#0d1117", card: "#161b22", accent: "#58a6ff", border: "#30363d", text: "#e6edf3" },
    tokens: {
      light: paletteTokens({
        background: "#f6f8fa",
        selectionBackground: "rgba(9, 105, 218, 0.15)",
        foreground: "#1f2328",
        card: "#ffffff",
        cardSolid: "#ffffff",
        primary: "#0969da",
        link: "#0968d9",
        primaryForeground: "#ffffff",
        secondary: "#eaeef2",
        muted: "#eaeef2",
        mutedForeground: "#59636e",
        codeBackground: "#eff1f3",
        accent: "#ddf4ff",
        accentForeground: "#0550ae",
        border: "#d1d9e0",
        borderStrong: "#afb8c1",
        ring: "#0969da",
        sidebar: "#f6f8fa",
        shellBackground: "linear-gradient(180deg, #fbfcfd 0%, #f6f8fa 100%)",
      }),
      dark: paletteTokens({
        background: "#0d1117",
        selectionBackground: "rgba(88, 166, 255, 0.39)",
        codeSelection: "rgba(88, 166, 255, 0.24)",
        foreground: "#e6edf3",
        card: "rgba(22, 27, 34, 0.72)",
        cardSolid: "#161b22",
        popover: "rgba(22, 27, 34, 0.9)",
        primary: "#58a6ff",
        primaryForeground: "#0d1117",
        secondary: "#21262d",
        muted: "#21262d",
        mutedForeground: "#8b949e",
        codeBackground: "#1c2128",
        accent: "#121d2f",
        accentForeground: "#58a6ff",
        border: "#30363d",
        borderStrong: "#444c56",
        ring: "#58a6ff",
        sidebar: "rgba(13, 17, 23, 0.75)",
        sidebarPrimaryForeground: "#0d1117",
        shellBackground: "var(--background)",
      }),
    },
  },
  {
    id: "catppuccin",
    label: "Catppuccin",
    blurb: "Soft pastels — Latte & Mocha.",
    light: {
      bg: "#eff1f5",
      card: "#ffffff",
      accent: "#8839ef",
      border: "#ccd0da",
      text: "#4c4f69",
    },
    dark: { bg: "#1e1e2e", card: "#313244", accent: "#cba6f7", border: "#45475a", text: "#cdd6f4" },
    tokens: {
      light: paletteTokens({
        background: "#eff1f5",
        selectionBackground: "rgba(136, 57, 239, 0.15)",
        foreground: "#4c4f69",
        card: "#ffffff",
        cardSolid: "#ffffff",
        primary: "#8839ef",
        link: "#8739ec",
        primaryForeground: "#ffffff",
        secondary: "#e6e9ef",
        muted: "#e6e9ef",
        mutedForeground: "#6c6f85",
        codeBackground: "#e6e9ef",
        accent: "#ccd0da",
        accentForeground: "#8839ef",
        border: "#ccd0da",
        borderStrong: "#acb0be",
        ring: "#8839ef",
        brandAccent: "#ea76cb",
        sidebar: "#e6e9ef",
        shellBackground: "linear-gradient(160deg, #f2f3f7 0%, #eff1f5 60%, #e9ecf2 100%)",
      }),
      dark: paletteTokens({
        background: "#1e1e2e",
        // The body text sits at the 4.5:1 edge over the wash; rosewater is the
        // lightest Catppuccin text.
        selectionBackground: "rgba(203, 166, 247, 0.26)",
        codeSelection: "rgba(203, 166, 247, 0.16)",
        selectionForeground: "#f5e0dc",
        foreground: "#cdd6f4",
        card: "rgba(49, 50, 68, 0.6)",
        cardSolid: "#282938",
        popover: "rgba(24, 24, 37, 0.92)",
        primary: "#cba6f7",
        primaryForeground: "#1e1e2e",
        secondary: "#313244",
        muted: "#313244",
        mutedForeground: "#a6adc8",
        codeBackground: "#181825",
        accent: "#45475a",
        accentForeground: "#cba6f7",
        border: "#45475a",
        borderStrong: "#585b70",
        ring: "#cba6f7",
        sidebar: "rgba(24, 24, 37, 0.8)",
        shellBackground: "var(--background)",
      }),
    },
  },
  {
    id: "gruvbox",
    label: "Gruvbox",
    blurb: "Warm retro earth tones.",
    light: {
      bg: "#fbf1c7",
      card: "#fffdf2",
      accent: "#d65d0e",
      border: "#e6d5a8",
      text: "#3c3836",
    },
    dark: { bg: "#282828", card: "#3c3836", accent: "#fe8019", border: "#504945", text: "#ebdbb2" },
    tokens: {
      light: paletteTokens({
        background: "#fbf1c7",
        selectionBackground: "rgba(214, 93, 14, 0.18)",
        foreground: "#3c3836",
        card: "#fffdf2",
        cardSolid: "#fffdf2",
        primary: "#d65d0e",
        link: "#9d360a",
        primaryForeground: "#ffffff",
        secondary: "#ebdbb2",
        muted: "#ebdbb2",
        mutedForeground: "#7c6f64",
        codeBackground: "#ebdbb2",
        accent: "#f2e5bc",
        accentForeground: "#af3a03",
        border: "#e6d5a8",
        borderStrong: "#bdae93",
        ring: "#d65d0e",
        sidebar: "#f4e8bc",
        shellBackground: "linear-gradient(160deg, #fbf3cd 0%, #fbf1c7 55%, #f7ecbb 100%)",
      }),
      dark: paletteTokens({
        background: "#282828",
        selectionBackground: "rgba(254, 128, 25, 0.34)",
        codeSelection: "rgba(254, 128, 25, 0.24)",
        foreground: "#ebdbb2",
        card: "rgba(60, 56, 54, 0.6)",
        cardSolid: "#32302f",
        popover: "rgba(29, 32, 33, 0.92)",
        primary: "#fe8019",
        primaryForeground: "#282828",
        secondary: "#3c3836",
        muted: "#3c3836",
        mutedForeground: "#a89984",
        codeBackground: "#1d2021",
        accent: "#504945",
        accentForeground: "#fe8019",
        border: "#504945",
        borderStrong: "#665c54",
        ring: "#fe8019",
        sidebar: "rgba(29, 32, 33, 0.8)",
        shellBackground: "var(--background)",
      }),
    },
  },
  {
    id: "solarized",
    label: "Solarized",
    blurb: "Precision colors in Solarized Light & Dark.",
    light: {
      bg: "#fdf6e3",
      card: "#eee8d5",
      accent: "#268bd2",
      border: "#c1c5bb",
      text: "#657b83",
    },
    dark: {
      bg: "#002b36",
      card: "#073642",
      accent: "#268bd2",
      border: "#304f5c",
      text: "#839496",
    },
    tokens: {
      light: paletteTokens({
        background: "#fdf6e3",
        selectionBackground: "rgba(38, 139, 210, 0.15)",
        codeSelection: "rgba(38, 139, 210, 0.16)",
        // base02: the body text (base00) is too light over the wash.
        selectionForeground: "#073642",
        foreground: "#657b83",
        card: "#eee8d5",
        cardSolid: "#eee8d5",
        primary: "#268bd2",
        link: "#026287",
        primaryForeground: "#fdf6e3",
        secondary: "#eee8d5",
        // Keep interactive rows visible over the base2 popover surface.
        muted: "#d6d4c6",
        mutedForeground: "#586e75",
        codeBackground: "#eee8d5",
        accent: "#eee8d5",
        accentForeground: "#268bd2",
        border: "#c1c5bb",
        borderStrong: "#aeb6af",
        ring: "#268bd2",
        brandAccent: "#6c71c4",
        sidebar: "#eee8d5",
        // base02 rather than the body text's base00, so muted session titles in
        // base01 read dimmer than the rest.
        sidebarForeground: "#073642",
        shellBackground: "#fdf6e3",
      }),
      dark: paletteTokens({
        background: "#002b36",
        selectionBackground: "rgba(38, 139, 210, 0.42)",
        codeSelection: "rgba(38, 139, 210, 0.26)",
        // base2, for the same reason as light mode.
        selectionForeground: "#eee8d5",
        foreground: "#839496",
        card: "#073642",
        cardSolid: "#073642",
        popover: "#073642",
        primary: "#268bd2",
        link: "#6ab8d0",
        primaryForeground: "#fdf6e3",
        secondary: "#073642",
        // Keep interactive rows visible over the base02 popover surface.
        muted: "#1d474f",
        mutedForeground: "#93a1a1",
        codeBackground: "#073642",
        accent: "#073642",
        accentForeground: "#2aa198",
        border: "#304f5c",
        borderStrong: "#3f5f69",
        ring: "#268bd2",
        brandAccent: "#6c71c4",
        sidebar: "#073642",
        // base2 rather than base0, for the same reason as light mode.
        sidebarForeground: "#eee8d5",
        sidebarPrimaryForeground: "#fdf6e3",
        shellBackground: "var(--background)",
      }),
    },
  },
  {
    id: "nord",
    label: "Nord",
    blurb: "Arctic frost blues over polar-night neutrals.",
    light: {
      bg: "#eceff4",
      card: "#e5e9f0",
      accent: "#5e81ac",
      border: "#d8dee9",
      text: "#2e3440",
    },
    dark: { bg: "#2e3440", card: "#3b4252", accent: "#88c0d0", border: "#4c566a", text: "#eceff4" },
    tokens: {
      light: paletteTokens({
        background: "#eceff4",
        selectionBackground: "rgba(94, 129, 172, 0.25)",
        foreground: "#2e3440",
        card: "#e5e9f0",
        cardSolid: "#e5e9f0",
        primary: "#5e81ac",
        link: "#355e86",
        primaryForeground: "#eceff4",
        secondary: "#d8dee9",
        muted: "#d8dee9",
        mutedForeground: "#4c566a",
        codeBackground: "#d8dee9",
        accent: "#e5e9f0",
        accentForeground: "#5e81ac",
        border: "#d8dee9",
        borderStrong: "#81a1c1",
        ring: "#5e81ac",
        sidebar: "#e5e9f0",
        sidebarAccent: "#d8dee9",
        shellBackground: "linear-gradient(160deg, #eceff4 0%, #e5e9f0 55%, #d8dee9 100%)",
      }),
      dark: paletteTokens({
        background: "#2e3440",
        // The body text, already the lightest Nord colour, only stays at 4.5:1
        // over the muted surface up to here.
        selectionBackground: "rgba(136, 192, 208, 0.25)",
        codeSelection: "rgba(136, 192, 208, 0.19)",
        foreground: "#eceff4",
        card: "rgba(59, 66, 82, 0.6)",
        cardSolid: "#3b4252",
        popover: "rgba(46, 52, 64, 0.92)",
        primary: "#88c0d0",
        link: "#8fc4d3",
        primaryForeground: "#2e3440",
        secondary: "#3b4252",
        muted: "#434c5e",
        // Between nord4 and nord3: nord4 is too close to the body text to read
        // as muted, and nord3 is unreadable here.
        mutedForeground: "#b8c0ce",
        codeBackground: "#3b4252",
        accent: "#434c5e",
        accentForeground: "#88c0d0",
        border: "#4c566a",
        borderStrong: "#81a1c1",
        ring: "#88c0d0",
        sidebar: "rgba(46, 52, 64, 0.8)",
        shellBackground: "var(--background)",
      }),
    },
  },
] as const;

// The operator palette from `branding.theme`, registered at runtime (see
// brandTheme.ts) because it has no generated CSS block.
let brandPalette: { meta: PaletteMeta; isDefault: boolean } | null = null;

/** Registers (or clears, with null) the operator palette. */
export function setBrandPalette(next: { meta: PaletteMeta; isDefault: boolean } | null): void {
  brandPalette = next;
}

/** Built-in palettes followed by the operator palette, when one is registered. */
export function allPalettes(): readonly PaletteMeta[] {
  return brandPalette ? [...PALETTES, brandPalette.meta] : PALETTES;
}

/** The palette used when the user has chosen none: the operator's default or Omni. */
export function defaultSelection(): ThemeSelection {
  return brandPalette?.isDefault ? brandPalette.meta.id : DEFAULT_PALETTE;
}

/**
 * Return whether a string is a supported palette id.
 *
 * localStorage can hold any stale or hand-edited value, so this type guard
 * lets call sites reject unknown ids before handing them to the UI or the DOM.
 *
 * @param value Palette string to validate, e.g. `"github"`.
 * @returns Whether the value is a built-in or registered palette id.
 */
export function isThemePalette(value: unknown): value is string {
  return typeof value === "string" && allPalettes().some((palette) => palette.id === value);
}

export function isThemeSelection(value: unknown): value is ThemeSelection {
  return value === "custom" || isThemePalette(value);
}

/**
 * Read the persisted palette.
 *
 * Returns the default when nothing is stored, on a server render (no `window`),
 * or when the stored value is missing/malformed — never throws, so a corrupt
 * entry can't break app boot.
 */
export function readThemePalette(): ThemeSelection {
  if (typeof window === "undefined") return DEFAULT_PALETTE;
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return defaultSelection();
    const parsed: unknown = JSON.parse(raw);
    return isThemeSelection(parsed) ? parsed : defaultSelection();
  } catch {
    return defaultSelection();
  }
}

/**
 * Persist the palette. The default or an unknown id clears the preference (reverting to the
 * default) rather than storing garbage. Swallows quota/access errors so a
 * failed write can't break the app.
 */
export function writeThemePalette(palette: ThemeSelection): void {
  if (typeof window === "undefined") return;
  try {
    if (!isThemeSelection(palette) || palette === defaultSelection()) {
      window.localStorage.removeItem(STORAGE_KEY);
      return;
    }
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(palette));
  } catch {
    // localStorage quota or access errors shouldn't break the app.
  }
}

/**
 * Apply the palette to the DOM by setting `data-theme` on the theme roots.
 * The generated `[data-theme]` blocks re-point the color tokens; the default
 * "omni" palette removes the attribute. This composes with the `.dark` mode
 * class untouched.
 *
 * Embedded, `getThemeRoots()` returns both the scope root (matched by the light
 * `:root[data-theme]` selectors) and the inner `.dark` root (matched by the
 * dark `.dark[data-theme]` selectors); standalone it's just the document root,
 * so behavior is unchanged.
 */
export function applyThemePalette(palette: ThemeSelection): void {
  const roots = getThemeRoots();
  if (roots.length === 0) return;
  const next = isThemeSelection(palette) ? palette : DEFAULT_PALETTE;
  for (const root of roots) {
    if (next === DEFAULT_PALETTE) {
      root.removeAttribute("data-theme");
    } else {
      root.setAttribute("data-theme", next);
    }
  }
}
