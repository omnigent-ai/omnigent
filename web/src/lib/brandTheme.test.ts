import { afterEach, describe, expect, it } from "vitest";
import {
  parseBrandTheme,
  readCachedBrandTheme,
  registerBrandTheme,
  registerCachedBrandTheme,
  syncBrandTheme,
} from "./brandTheme";
import {
  allPalettes,
  defaultSelection,
  isThemeSelection,
  PALETTES,
  readThemePalette,
  REQUIRED_PALETTE_TOKENS,
  writeThemePalette,
} from "./themePalette";

const mode = Object.fromEntries(REQUIRED_PALETTE_TOKENS.map((key) => [key, "#112233"] as const));
const rawTheme = { id: "acme", label: "Acme", blurb: "House colors", light: mode, dark: mode };

afterEach(() => {
  registerBrandTheme(null);
  localStorage.clear();
});

describe("parseBrandTheme", () => {
  it("accepts a complete palette and drops unknown tokens", () => {
    const theme = parseBrandTheme({ ...rawTheme, light: { ...mode, bogus: "#fff" } });
    expect(theme?.id).toBe("acme");
    expect(theme?.light).not.toHaveProperty("bogus");
  });

  it.each([
    ["a built-in id", { ...rawTheme, id: "nord" }],
    ["the custom id", { ...rawTheme, id: "custom" }],
    ["an id that is not a slug", { ...rawTheme, id: 'a"]{' }],
    ["a missing label", { ...rawTheme, label: " " }],
    ["a missing required token", { ...rawTheme, dark: { ...mode, primary: undefined } }],
    [
      "a value that breaks out of its declaration",
      { ...rawTheme, light: { ...mode, ring: "red;}" } },
    ],
    ["a url() value", { ...rawTheme, light: { ...mode, card: "url(https://example.com/x)" } }],
  ])("rejects %s", (_name, raw) => {
    expect(parseBrandTheme(raw)).toBeNull();
  });
});

describe("registered brand palette", () => {
  it("appears after the built-ins and is a valid selection with injected CSS", () => {
    registerBrandTheme(parseBrandTheme(rawTheme));
    expect(allPalettes().map((palette) => palette.id)).toEqual([
      ...PALETTES.map((p) => p.id),
      "acme",
    ]);
    expect(isThemeSelection("acme")).toBe(true);
    const css = document.getElementById("omnigent-brand-palette")?.textContent ?? "";
    expect(css).toContain(':root:not(.dark)[data-theme="acme"]');
    expect(css).toContain('.dark[data-theme="acme"]');
    registerBrandTheme(null);
    expect(isThemeSelection("acme")).toBe(false);
    expect(document.getElementById("omnigent-brand-palette")).toBeNull();
  });

  it("becomes the default only when flagged, and an explicit Omni choice persists", () => {
    registerBrandTheme(parseBrandTheme(rawTheme));
    expect(defaultSelection()).toBe("omni");

    registerBrandTheme(parseBrandTheme({ ...rawTheme, default: true }));
    expect(readThemePalette()).toBe("acme");
    writeThemePalette("omni");
    expect(readThemePalette()).toBe("omni");
    writeThemePalette("acme");
    expect(localStorage.getItem("omnigent:ui-theme-palette")).toBeNull();
  });

  it("restores the palette from the cache before the server answers", () => {
    syncBrandTheme(parseBrandTheme(rawTheme));
    registerBrandTheme(null);
    expect(readCachedBrandTheme()?.id).toBe("acme");
    registerCachedBrandTheme();
    expect(isThemeSelection("acme")).toBe(true);
    syncBrandTheme(null);
    expect(readCachedBrandTheme()).toBeNull();
  });
});
