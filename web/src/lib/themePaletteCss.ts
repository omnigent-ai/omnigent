// `.ts` extension: also loaded by the `generate-theme-palettes.mjs` node script.
import { PALETTE_TOKEN_CSS_NAMES, type PaletteMeta } from "./themePalette.ts";

export type PaletteMode = "light" | "dark";

/** CSS selector that applies palette `id` in `mode`; the default "omni" has no attribute. */
export function paletteSelector(id: string, mode: PaletteMode): string {
  if (id === "omni") {
    return mode === "light" ? ":root:not(.dark):not([data-theme])" : ".dark:not([data-theme])";
  }
  return mode === "light" ? `:root:not(.dark)[data-theme="${id}"]` : `.dark[data-theme="${id}"]`;
}

export function cssRule(selector: string, declarations: [string, string][]): string {
  return `${selector} {\n${declarations.map(([name, value]) => `  ${name}: ${value};`).join("\n")}\n}`;
}

/** The rule that sets every token of `palette` in `mode`. */
export function paletteCssRule(
  palette: PaletteMeta,
  mode: PaletteMode,
  selector = paletteSelector(palette.id, mode),
): string {
  const tokens = palette.tokens[mode];
  return cssRule(
    selector,
    Object.entries(PALETTE_TOKEN_CSS_NAMES).map(([key, cssName]) => [
      `--${cssName}`,
      tokens[key as keyof typeof tokens],
    ]),
  );
}
