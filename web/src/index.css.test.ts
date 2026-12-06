/// <reference types="node" />
// Node types via explicit reference: the app tsconfig is browser-only, and
// importing index.css?raw instead yields "" under vitest's CSS stubbing.
import { readdirSync, readFileSync } from "node:fs";
// lightningcss is the minifier @tailwindcss/vite runs during `vite build`
// (resolved from its dependency tree, so we test the version the build uses).
import { transform } from "lightningcss";
import { compile } from "tailwindcss";
import { type ComponentProps, createElement } from "react";
import { createPortal } from "react-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "./components/ui/tooltip";
import { MOBILE_BREAKPOINT_PX } from "./hooks/useIsMobileViewport";
import type * as UseTerminalsModule from "./hooks/useTerminals";
import {
  UI_FONT_SIZE_DEFAULT,
  UI_FONT_SIZE_MAX,
  UI_FONT_SIZE_MIN,
  UI_FONT_SIZE_MOBILE_DEFAULT,
} from "./lib/uiFontPreferences";
import { WorkspacePanel } from "./shell/WorkspacePanel";

// Rendering the real WorkspacePanel below is a layout test: stub its content
// children and data hooks (each exercised by its own suite) so the rail
// mounts without Monaco / xterm / query stacks.
vi.mock("./shell/FileViewer", () => ({ FileViewer: () => null }));
vi.mock("./shell/FilesPanel", () => ({ FilesPanel: () => null }));
vi.mock("./shell/SubagentsPanel", () => ({ SubagentsPanel: () => null }));
vi.mock("./components/BrowserPane/BrowserPane", () => ({ BrowserPane: () => null }));
vi.mock("./components/blocks/TerminalView", () => ({ TerminalView: () => null }));
vi.mock("./hooks/useTerminals", async (importOriginal) => ({
  ...(await importOriginal<typeof UseTerminalsModule>()),
  useTerminals: () => ({ terminals: [], isLoading: false, error: null }),
  useCreateTerminal: () => ({ mutate: () => {}, isPending: false, isError: false }),
}));
vi.mock("./hooks/useAgents", () => ({ useSessionAgent: () => ({ data: undefined }) }));

// Relative to the vitest root (web/) — import.meta.url is not a file://
// URL inside vitest's module graph, so it can't locate the file.
const indexCssSource = readFileSync("src/index.css", "utf8");
const generatedPaletteCssSource = readFileSync("src/themePalettes.generated.css", "utf8");
const centerGlowSvgSource = readFileSync("src/assets/omnigent-center-glow.svg", "utf8");
const cssSource = `${generatedPaletteCssSource}\n${indexCssSource}`;

// Innermost `selector { ... }` blocks with their match indices, shared by
// every rule-extraction below so the block grammar lives in one place.
const cssBlocks = [...cssSource.matchAll(/[^{}]+\{[^{}]*\}/g)];

// The layout variants and native-shell `@media` rules repeat Tailwind's md breakpoint in rem.
const BREAKPOINT_MD = `${MOBILE_BREAKPOINT_PX / 16}rem`;
/** `BREAKPOINT_MD` as regex source. */
const BREAKPOINT_MD_SOURCE = BREAKPOINT_MD.replace(/[\\.]/g, "\\$&");

/** Regex source for a `selector { @variant md|max-md {` opener: a raw rule on one side of the layout split. */
function layoutVariantRule(selector: string, variant: "md" | "max-md"): string {
  return String.raw`${selector} \{\s*@variant ${variant} \{`;
}

/** Top-level `@media` blocks in index.css that test the md breakpoint directly. */
const rawMdMediaBlocks = [
  ...indexCssSource.matchAll(
    new RegExp(String.raw`^@media [^{]*${BREAKPOINT_MD_SOURCE}[^{]*\{\n[\s\S]*?\n\}\n`, "gm"),
  ),
].map(([block]) => block);

describe("shared glass fallback", () => {
  it("uses the solid theme surface only when both backdrop filters are unsupported", () => {
    expect(indexCssSource).toMatch(
      /@supports not \(\(backdrop-filter: blur\(1px\)\) or \(-webkit-backdrop-filter: blur\(1px\)\)\)\s*\{\s*\.omni-glass-surface\s*\{\s*--omni-glass-background: var\(--card-solid\);/,
    );
  });
});

describe("composer picker single highlight", () => {
  const rules = cssBlocks
    .map(([block]) => block)
    .filter((block) => block.includes(".composer-agent-menu"));
  const highlightRule = rules.find((block) => block.includes("background-color: var(--muted)"))!;

  it("uses shared input and submenu state instead of stale native focus-visible", () => {
    expect(highlightRule).toBeDefined();
    const selectors = selectorOf(highlightRule).replace(/\s+/g, " ");
    expect(selectors).toContain('.composer-agent-menu[data-initial-selection="true"]');
    expect(selectors).toContain(
      '.composer-agent-menu[data-input-method="pointer"]:not([data-initial-selection="true"])',
    );
    expect(selectors).toContain(
      '.composer-agent-menu[data-input-method="keyboard"] .composer-agent-row:focus-within',
    );
    expect(selectors).toContain(
      '.composer-agent-menu .composer-agent-row:has(> [aria-haspopup="menu"][data-state="open"])',
    );
    const interactionSelectors = selectors.slice(
      selectors.indexOf(", .composer-agent-menu[data-input-method"),
    );
    expect(selectors).toContain('[data-active="true"]');
    expect(interactionSelectors).not.toContain('[data-active="true"]');
    expect(rules.join("\n")).not.toContain(":focus-visible");
    expect(
      rules.find((block) => selectorOf(block) === '.composer-agent-menu [role^="menuitem"]'),
    ).toContain("background-color: transparent");
  });

  it("uses pointer cursors only on enabled picker items", () => {
    const cursorRule = rules.find((block) => block.includes("cursor: pointer"))!;
    const { getByTestId } = render(
      createElement(
        "div",
        { className: "composer-agent-menu" },
        createElement("div", { role: "menuitem", "data-testid": "enabled" }),
        createElement("div", {
          role: "menuitemcheckbox",
          "data-testid": "disabled",
          "data-disabled": "",
        }),
      ),
    );
    expect(getByTestId("enabled").matches(selectorOf(cursorRule))).toBe(true);
    expect(getByTestId("disabled").matches(selectorOf(cursorRule))).toBe(false);
    cleanup();
  });
});

/* Regression test for the "transparent dropdown in prod" bug.
 *
 * Dark mode renders popovers/cards with a semi-transparent background that
 * relies on `backdrop-filter` glass rules in index.css. LightningCSS
 * collapses an unprefixed + `-webkit-` declaration pair into a single
 * logical declaration, keeping only the LAST one written. With the
 * unprefixed property first, the built CSS ended up with only
 * `-webkit-backdrop-filter` — which Chrome ignores — so menus turned
 * see-through in `npm run build` output while `npm run dev` looked fine.
 *
 * This test minifies the actual glass rules from index.css the same way
 * the build does and fails if either form of backdrop-filter is lost.
 */

// Tailwind v4 browser baseline (Safari 16.4, Chrome 111, Firefox 128),
// mirroring the targets the build minifies against. Safari <18 needs the
// -webkit- prefix for backdrop-filter; Chrome/Firefox need it unprefixed.
const TARGETS = {
  safari: (16 << 16) | (4 << 8),
  chrome: 111 << 16,
  firefox: 128 << 16,
};

// Matches `backdrop-filter:` declarations but not `-webkit-backdrop-filter:`.
const UNPREFIXED_DECL = /(?<![-\w])backdrop-filter\s*:/;
const WEBKIT_DECL = /-webkit-backdrop-filter\s*:/;

/** The selector text of an extracted rule block, minus any leading comment. */
function selectorOf(rule: string): string {
  return rule
    .slice(0, rule.indexOf("{"))
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .trim();
}

/** Innermost `selector { ... }` blocks that declare backdrop-filter. */
function extractBackdropFilterRules(): string[] {
  // Require a `:` so blocks that merely mention backdrop-filter in a
  // comment (e.g. the dark-token block) are not treated as glass rules.
  return cssBlocks.map(([block]) => block).filter((block) => UNPREFIXED_DECL.test(block));
}

describe("index.css backdrop-filter glass rules", () => {
  const rules = extractBackdropFilterRules();

  it("has the glass rules this test exists to protect", () => {
    // 2 today: the bg-card frosted surfaces and the popover/menu rule.
    // 0 or 1 means a rule was removed/renamed — update or delete this test.
    expect(rules.length).toBeGreaterThanOrEqual(2);
  });

  it.each(rules.map((rule) => [rule.trim().slice(0, 60), rule] as const))(
    "keeps both backdrop-filter forms after build minification: %s",
    (_label, rule) => {
      const minified = new TextDecoder().decode(
        transform({
          filename: "index.css",
          code: new TextEncoder().encode(rule),
          minify: true,
          targets: TARGETS,
        }).code,
      );

      // Chrome/Firefox only honor the unprefixed property. Losing it is the
      // exact prod-only transparency bug: LightningCSS keeps the last of a
      // prefixed/unprefixed pair, so `-webkit-` must be declared FIRST.
      expect(minified, "unprefixed backdrop-filter was dropped by minification").toMatch(
        UNPREFIXED_DECL,
      );
      // Safari 16.4-17 only honor the -webkit- form; it must survive too.
      expect(minified, "-webkit-backdrop-filter was dropped by minification").toMatch(WEBKIT_DECL);
    },
  );
});

describe("palette-aware surface composition", () => {
  const lightTokens = indexCssSource.match(/:root \{[^}]*\}/)?.[0];
  const darkTokens = indexCssSource.match(/\.dark \{[^}]*\}/)?.[0];
  const appShellRule = indexCssSource.match(/\.dark \.app-shell \{[^}]*\}/)?.[0];
  const sidebarRule = indexCssSource.match(
    /\.dark \.omnigent-native-sidebar-surface,[\s\S]*?\.dark \.omnigent-sidebar-panel \{[^}]*\}/,
  )?.[0];
  const composerRule = indexCssSource.match(/\.dark \.composer-reference-surface \{[^}]*\}/)?.[0];
  const composerContextRule = indexCssSource.match(/\.composer-context-bar \{[^}]*\}/)?.[0];
  const dockedComposerContextRule = indexCssSource.match(
    /\.composer-context-bar\.rounded-t-none \{[^}]*\}/,
  )?.[0];
  const lightMenuRule = indexCssSource.match(/:root:not\(\.dark\) \.menu-surface \{[^}]*\}/)?.[0];
  const menuRule = indexCssSource.match(/\.dark \.menu-surface \{[^}]*\}/)?.[0];
  const cardRule = extractBackdropFilterRules().find((rule) => rule.includes(".bg-card"));

  it("keeps generated palette CSS limited to root tokens", () => {
    expect(generatedPaletteCssSource).not.toContain(".app-shell");
    expect(generatedPaletteCssSource).not.toContain(".conversations-sidebar");
    expect(generatedPaletteCssSource).toContain("--shell-background:");
    expect(generatedPaletteCssSource).toContain("--sidebar-background:");
  });

  it("uses the palette canvas under the fixed white SVG glow", () => {
    expect(darkTokens).toContain("--app-shell-bg: var(--background)");
    expect(darkTokens).toContain("--session-composer-mask-bg: var(--app-shell-bg)");
    expect(appShellRule).toContain("background-color: var(--app-shell-bg)");
    expect(appShellRule).toContain('background-image: url("./assets/omnigent-center-glow.svg")');
    const stopColors = [...centerGlowSvgSource.matchAll(/stop-color="([^"]+)"/g)].map(
      (match) => match[1],
    );
    expect(stopColors).toHaveLength(7);
    expect(new Set(stopColors)).toEqual(new Set(["white"]));
    expect(centerGlowSvgSource).toContain('baseFrequency="1.15"');
    expect(centerGlowSvgSource).toContain('slope="0.012"');
    expect(centerGlowSvgSource).toContain('filter="url(#microDither)"');
    expect(centerGlowSvgSource).toContain('opacity="0.32"');
  });

  it("keeps sidebar, menu, and card effects white over semantic bases", () => {
    expect(darkTokens).toContain("linear-gradient(transparent 35%, rgb(255 255 255 / 6%))");
    expect(darkTokens).toContain("linear-gradient(135deg, rgb(255 255 255 / 4%)");
    expect(darkTokens).toContain(
      "--composer-surface-bg: color-mix(in srgb, var(--app-shell-bg) 95%, white)",
    );
    expect(darkTokens).toContain("--menu-surface-bg: var(--composer-surface-bg)");
    expect(darkTokens).toContain("color-mix(in srgb, var(--card) 95%, white)");
    expect(darkTokens).not.toContain("#5c306c");
    expect(sidebarRule).toContain("background-color: var(--sidebar)");
    expect(composerRule).toContain("background-color: var(--composer-surface-bg)");
    expect(menuRule).toContain("background-color: var(--menu-surface-bg)");
    expect(cardRule).toContain("background-color: var(--card-surface-bg)");
  });

  it("keeps the composer context bar mode-aware", () => {
    expect(lightTokens).toContain(
      "--composer-header-bg: color-mix(in srgb, var(--background) 94%, black)",
    );
    expect(darkTokens).toContain(
      "--composer-header-bg: color-mix(in srgb, var(--app-shell-bg) 97%, white)",
    );
    expect(composerContextRule).toContain("background-color: var(--composer-header-bg)");
    expect(dockedComposerContextRule).toContain("border-top-width: 0");
    expect(dockedComposerContextRule).toContain("border-top-left-radius: 0");
    expect(dockedComposerContextRule).toContain("border-top-right-radius: 0");
  });

  it("keeps primary CTA colors independent from palette accents", () => {
    expect(lightTokens).toContain("--primary-cta: #11171c");
    expect(lightTokens).toContain("--primary-cta-foreground: #fff");
    expect(darkTokens).toContain("--primary-cta: #e8ecf0");
    expect(darkTokens).toContain("--primary-cta-foreground: #11171c");
    expect(generatedPaletteCssSource).not.toContain("--primary-cta");
  });

  it("keeps menu surfaces white in light mode", () => {
    expect(lightMenuRule).toContain("background-color: #fff");
    expect(lightMenuRule).toContain("border: 1px solid rgb(0 0 0 / 8%)");
  });

  it("does not let surface shorthands erase fixed effect layers", () => {
    for (const rule of [sidebarRule, menuRule, cardRule]) {
      expect(rule).toBeDefined();
      expect(rule).not.toMatch(/(?<!-)background\s*:/);
    }
  });
});

/* Regression test for the "page gets wider when the kebab menu opens" bug.
 *
 * The bg-card glass rule used to exclude `[aria-hidden="true"]` to skip
 * visually collapsed panels. But Radix's modal a11y hiding sets
 * aria-hidden="true" on the OPEN sidebar while a menu/dialog is up, which
 * dropped the rule's 1px border and reflowed every sidebar row 2px wider
 * (titles gained a character). The rule now keys on `data-collapsed`,
 * which only the panels themselves set. This test runs the actual selector
 * from index.css against a real DOM to pin that contract.
 */
describe("index.css bg-card glass rule selector", () => {
  // The selector of the rule declaring the bg-card glass border/blur.
  const cardRule = extractBackdropFilterRules().find((rule) => rule.includes(".bg-card"))!;
  const selector = selectorOf(cardRule);

  function makeAside(): HTMLElement {
    const dark = document.createElement("div");
    dark.className = "dark";
    const aside = document.createElement("aside");
    aside.className = "conversations-sidebar flex flex-col bg-card";
    dark.appendChild(aside);
    document.body.appendChild(dark);
    return aside;
  }

  it("matches an open bg-card panel even while Radix marks it aria-hidden", () => {
    const aside = makeAside();
    // Open panel: glass border applies.
    expect(aside.matches(selector)).toBe(true);
    // Radix hideOthers sets aria-hidden="true" on open panels whenever a
    // modal menu/dialog is up. The glass styling must NOT react to it —
    // if this fails, opening the session kebab menu drops the sidebar's
    // 1px border again and every row reflows 2px wider.
    aside.setAttribute("aria-hidden", "true");
    expect(aside.matches(selector)).toBe(true);
    aside.remove();
  });

  it("stops matching when the panel marks itself collapsed", () => {
    const aside = makeAside();
    // Closed panels (w-0) set data-collapsed; the glass border/shadow must
    // not paint them as a glowing strip along the screen edge.
    aside.setAttribute("data-collapsed", "true");
    expect(aside.matches(selector)).toBe(false);
    aside.remove();
  });

  it("applies the same glass composition to nested bg-card surfaces", () => {
    const aside = makeAside();
    const nested = document.createElement("div");
    nested.className = "bg-card";
    aside.appendChild(nested);
    expect(nested.matches(selector)).toBe(true);
    aside.remove();
  });
});

describe("workspace panel content border", () => {
  const surfaceRule = cssBlocks
    .map(([block]) => block)
    .find(
      (block) =>
        block.includes("[data-workspace-panel-content] > *") &&
        block.includes("border: none !important"),
    )!;

  it("leaves the rail edge intact while removing nested surface borders", () => {
    const dark = document.createElement("div");
    dark.className = "dark";
    const rail = document.createElement("aside");
    rail.setAttribute("aria-label", "Workspace");
    const content = document.createElement("div");
    content.setAttribute("data-workspace-panel-content", "");
    const surface = document.createElement("div");
    surface.className = "bg-card";
    content.appendChild(surface);
    rail.appendChild(content);
    dark.appendChild(rail);
    document.body.appendChild(dark);

    const selector = selectorOf(surfaceRule);
    expect(surface.matches(selector)).toBe(true);
    expect(rail.matches(selector)).toBe(false);
    dark.remove();
  });
});

describe("workspace rail open motion", () => {
  // The rule that shows an open rail; the classic rail names its state data-state, the tabs
  // rail data-rail-state, so a toggle there doesn't restyle everything Radix styles by data-state.
  const openRule = indexCssSource.match(/([^{}]*\[data-rail-state="open"\][^{}]*)\{/)?.[1] ?? "";

  it.each([
    ["data-state", "the classic rail"],
    ["data-rail-state", "the tabs rail"],
  ])("shows an open rail that names its state %s (%s)", (attribute) => {
    const rail = document.createElement("aside");
    rail.className = "workspace-panel-motion";
    rail.setAttribute(attribute, "open");
    expect(rail.matches(openRule.trim())).toBe(true);
    rail.setAttribute(attribute, "closed");
    expect(rail.matches(openRule.trim())).toBe(false);
  });

  // Where an animated open starts from; the selector list inside @starting-style.
  const startingRule =
    indexCssSource.match(/@starting-style\s*\{([^{}]*\.workspace-panel-motion[^{}]*)\{/)?.[1] ?? "";

  it.each([
    ["data-state", "the classic rail"],
    ["data-rail-state", "the tabs rail"],
  ])("animates an open rail that names its state %s (%s) from its start", (attribute) => {
    const rail = document.createElement("aside");
    rail.className = "workspace-panel-motion";
    rail.setAttribute(attribute, "open");
    expect(rail.matches(startingRule.trim())).toBe(false);
    rail.setAttribute("data-animate-visibility", "");
    expect(rail.matches(startingRule.trim())).toBe(true);
    rail.setAttribute(attribute, "closed");
    expect(rail.matches(startingRule.trim())).toBe(false);
  });
});

describe("index.css app-shell viewport lock", () => {
  const rule = cssBlocks
    .map(([block]) => block)
    .find((block) => block.includes("body:has(.app-shell)") && /overflow\s*:\s*hidden/.test(block));

  it("locks both document roots while the fixed app shell is mounted", () => {
    expect(rule, "the app-shell viewport lock is gone from index.css").toBeDefined();
    expect(rule).toContain("html:has(.app-shell)");
    expect(rule).toContain("body:has(.app-shell)");
  });
});

const allWidthNativeLayoutRules = [
  ["iOS keyboard viewport", "[data-ios-native].app-shell", "--omnigent-viewport-height"],
  ["native chat header", ".chat-header", "--omnigent-safe-top"],
  ["native task preview", ".chat-tasks-preview", "--omnigent-safe-top"],
] as const;

describe("index.css native tablet layout", () => {
  it.each(allWidthNativeLayoutRules)(
    "keeps the %s rule outside width media queries",
    (_, selector, value) => {
      const matches = cssBlocks.filter(
        ([block]) => block.includes(selector) && block.includes(value),
      );
      expect(matches, `missing the all-width ${selector} rule`).toHaveLength(1);

      const before = cssSource.slice(0, matches[0].index!);
      const opens = (before.match(/\{/g) ?? []).length;
      const closes = (before.match(/\}/g) ?? []).length;
      expect(opens - closes, `${selector} must not sit inside an at-rule`).toBe(0);
    },
  );
});

const nativeScrollFadeContracts = [
  {
    platform: "iOS/iPadOS",
    selector: "[data-ios-native] .chat-scroll-fade",
    transparentStop: "transparent calc(48px + var(--omnigent-inset-top))",
    opaqueStop: "black calc(80px + var(--omnigent-inset-top))",
  },
  {
    platform: "Android",
    selector: "[data-android-native] .chat-scroll-fade",
    transparentStop: "transparent var(--fade-start)",
    opaqueStop: "black calc(var(--fade-start) + 32px)",
  },
] as const;

describe("index.css native status-bar scroll fades", () => {
  it.each(nativeScrollFadeContracts)(
    "keeps the %s top fade inset-aware at every viewport width",
    ({ selector, transparentStop, opaqueStop }) => {
      const rule = cssBlocks.find(([block]) => selectorOf(block).replace(/\s+/g, " ") === selector);
      expect(rule, `missing native scroll fade for ${selector}`).toBeDefined();
      expect(rule![0]).toContain(transparentStop);
      expect(rule![0]).toContain(opaqueStop);

      const before = cssSource.slice(0, rule!.index!);
      const opens = (before.match(/\{/g) ?? []).length;
      const closes = (before.match(/\}/g) ?? []).length;
      expect(opens - closes, `${selector} must not sit inside a width media query`).toBe(0);
    },
  );
});

describe("index.css native header glass", () => {
  it("reaches the glass up over the status bar at every width", () => {
    const glass = cssBlocks.find(
      ([block]) =>
        selectorOf(block).replace(/\s+/g, " ") ===
        ":is([data-ios-native], [data-android-native]) .session-header-glass::before",
    );
    expect(glass).toBeDefined();
    expect(glass![0]).toContain(
      "--status-bar-extension: max(0px, calc(var(--omnigent-safe-top) - 0.5rem))",
    );
    expect(glass![0]).toContain("top: calc(-1 * var(--status-bar-extension))");
    // The 55% fade stop stays relative to the header box, not the taller glass.
    expect(glass![0]).toContain(
      "black calc(var(--status-bar-extension) + (100% - var(--status-bar-extension)) * 0.55)",
    );
    const before = cssSource.slice(0, glass!.index!);
    expect((before.match(/\{/g) ?? []).length - (before.match(/\}/g) ?? []).length).toBe(0);
  });
});

describe("index.css native transcript top padding", () => {
  it("pads only unpinned transcripts so a pinned plan gets no extra gap", () => {
    const padded = cssBlocks.filter(([block]) =>
      block.includes(
        "padding-top: calc(var(--omnigent-header-height) + 1.5rem + var(--omnigent-inset-top))",
      ),
    );
    expect(padded.map(([block]) => selectorOf(block).replace(/\s+/g, " "))).toEqual([
      ":is([data-ios-native], [data-android-native]) .chat-scroll-fade .chat-conversation-content",
    ]);
  });
});

describe("index.css native fold-row snap", () => {
  it("snaps Worked for rows below the inset-aware top fade on both native shells", () => {
    const snaps = cssBlocks.filter(([block]) =>
      block.includes("scroll-margin-top: calc(88px + var(--omnigent-inset-top))"),
    );
    expect(snaps.map(([block]) => selectorOf(block).replace(/\s+/g, " "))).toEqual([
      ":is([data-ios-native], [data-android-native]) .turn-fold-row",
    ]);
  });
});

describe("index.css native Settings status bar", () => {
  const ruleFor = (selector: string) =>
    cssBlocks.find(([block]) => selectorOf(block).replace(/\s+/g, " ") === selector);
  const mediaOf = (index: number) => {
    const before = cssSource.slice(0, index);
    return before.slice(before.lastIndexOf("@media")).split("{")[0];
  };

  it("extends the phone header backdrop over the status bar instead of masking", () => {
    const backdrop = ruleFor(
      ":is([data-ios-native], [data-android-native]) .settings-mobile-header::before",
    );
    expect(backdrop).toBeDefined();
    expect(backdrop![0]).toContain("top: calc(-1 * var(--header-offset))");
    expect(mediaOf(backdrop!.index!)).toContain("width < 73.8125rem");
  });

  it("masks the status bar on wide settings pages only", () => {
    const mask = ruleFor(":is([data-ios-native], [data-android-native]) .settings-page-scroll");
    expect(mask).toBeDefined();
    expect(mask![0]).toContain("transparent var(--omnigent-safe-top)");
    expect(mediaOf(mask!.index!)).toContain("width >= 73.8125rem");
  });
});

/* The unified native-panel rule: one ungated :is() list covering the
 * Workspace rail, the conversations sidebar, and every push panel / rail-tab
 * drawer. The assertions below apply it verbatim — media-stripping a gated
 * rule would assert padding the md+ layout never applies. */
// Every block carrying panel testids + the safe-area fold (a single rule
// today). Matching ALL blocks, not the first, so if the rule is ever split
// no trailing block's panels silently escape the assertions below.
const nativePanelBlocks = cssBlocks
  .filter(([block]) => block.includes('data-testid="') && block.includes("--omnigent-safe-top"))
  .map((match) => ({ block: match[0], index: match.index! }));
const nativePanelRule = nativePanelBlocks.map(({ block }) => block).join("\n");
const rootSafeAreaRule =
  cssBlocks.find(
    ([block]) => block.includes(":root") && block.includes("--omnigent-safe-top"),
  )?.[0] ?? "";

/* Panel testids DERIVED from the index.css rule, so the stub coverage tracks
 * the rule. Derivation alone can't catch deletion, though: dropping a testid
 * from the rule shrinks the derived list with it and stays green, so
 * REQUIRED_PANEL_TEST_IDS anchors the rule to an independent, hand-maintained
 * expectation. */
const cssPanelTestIds = [...nativePanelRule.matchAll(/data-testid="([^"]+)"/g)]
  .map((match) => match[1])
  .sort();

/* Panels that MUST carry the safe-area fold (sorted). The drift guard below
 * compares the rule against this list, so deleting a testid from the unified
 * rule fails even though the derived list shrinks with it. Update it when a
 * panel deliberately joins or leaves the rule. The rail-tab drawers
 * (shells / subagents / todos) are covered through the shared
 * `.mobile-panel-drawer` class rather than per-drawer testids. */
const REQUIRED_PANEL_TEST_IDS = [
  "execution-logs-panel",
  "file-viewer",
  "files-panel-drawer",
  "terminals-panel",
];

/** Runs `assertions` with `css` applied to the document, then removes it. */
function withStyle(css: string, assertions: () => void): void {
  const style = document.createElement("style");
  style.textContent = css;
  document.head.appendChild(style);
  try {
    assertions();
  } finally {
    style.remove();
  }
}

/** The four safe-area vars must land on the element's padding, edge for edge.
 * Lateral edges are min()-capped to the surface's published reservation (see
 * the sliver-rail suite); without the var the cap falls back to the full inset. */
function expectSafeAreaPadding(element: HTMLElement): void {
  const computed = getComputedStyle(element);
  expect(computed.paddingTop).toBe("var(--omnigent-safe-top)");
  expect(computed.paddingBottom).toBe("var(--omnigent-safe-bottom)");
  expect(computed.paddingLeft).toBe(
    "min(var(--omnigent-safe-left), var(--omnigent-lateral-inset-cap))",
  );
  expect(computed.paddingRight).toBe(
    "min(var(--omnigent-safe-right), var(--omnigent-lateral-inset-cap))",
  );
}

/** The rule must leave the element alone — all four padding edges stay 0. */
function expectZeroPadding(element: HTMLElement): void {
  const computed = getComputedStyle(element);
  expect(computed.paddingTop).toBe("0");
  expect(computed.paddingBottom).toBe("0");
  expect(computed.paddingLeft).toBe("0");
  expect(computed.paddingRight).toBe("0");
}

/** Mounts a native-shell root with the unified rule applied, hands it to
 * `assertions`, then removes both. */
function withNativeShell(
  platform: "android" | "ios",
  assertions: (shell: HTMLElement) => void,
): void {
  withStyle(nativePanelRule, () => {
    const shell = document.createElement("div");
    shell.setAttribute(`data-${platform}-native`, "");
    document.body.appendChild(shell);
    try {
      assertions(shell);
    } finally {
      shell.remove();
    }
  });
}

/* Mounts the rail, the sidebar, and every derived panel testid under a
 * native-shell root and asserts the four-edge fold on each. */
function assertNativePanelPadding(platform: "android" | "ios"): void {
  withNativeShell(platform, (shell) => {
    const rail = document.createElement("aside");
    rail.setAttribute("aria-label", "Workspace");
    shell.appendChild(rail);
    expectSafeAreaPadding(rail);
    const sidebar = document.createElement("div");
    sidebar.className = "conversations-sidebar";
    shell.appendChild(sidebar);
    expectSafeAreaPadding(sidebar);
    for (const testId of cssPanelTestIds) {
      const panel = document.createElement("div");
      panel.dataset.testid = testId;
      shell.appendChild(panel);
      expectSafeAreaPadding(panel);
    }
    // Rail-tab drawers carry no testid in the rule — the shared
    // MobilePanelDrawer class folds the inset onto all of them.
    const drawer = document.createElement("div");
    drawer.className = "mobile-panel-drawer";
    shell.appendChild(drawer);
    expectSafeAreaPadding(drawer);
  });
}

describe("index.css native safe-area layout", () => {
  it("folds Android and browser safe areas on both lateral edges", () => {
    withStyle(rootSafeAreaRule, () => {
      const computed = getComputedStyle(document.documentElement);
      expect(computed.getPropertyValue("--omnigent-safe-left")).toContain(
        "--omnigent-android-safe-area-left",
      );
      expect(computed.getPropertyValue("--omnigent-safe-right")).toContain(
        "--omnigent-android-safe-area-right",
      );
    });
  });

  it("has the unified native panel rule this suite asserts against", () => {
    expect(nativePanelRule, "the native full-height panel rule is gone").not.toBe("");
    expect(cssPanelTestIds.length).toBeGreaterThan(0);
  });

  it("keeps every required panel testid in the index.css rule", () => {
    // Independent of the Kotlin sheet: deleting a testid from BOTH
    // stylesheets shrinks the derived lists together, so only this
    // checked-in expectation still fails on that edit.
    expect(cssPanelTestIds).toEqual(expect.arrayContaining(REQUIRED_PANEL_TEST_IDS));
    // The rail-tab drawers ride on the class every MobilePanelDrawer sets.
    expect(nativePanelRule).toContain(".mobile-panel-drawer");
  });

  it("keeps the unified rule at stylesheet top level, outside any at-rule", () => {
    // cssBlocks matches innermost blocks, so re-wrapping the rule in
    // e.g. a below-md @media query would leave every other assertion here
    // green while silently dropping the md+ coverage this change exists
    // for. Brace depth must be 0 where each matching block starts.
    expect(nativePanelBlocks.length).toBeGreaterThan(0);
    for (const { index } of nativePanelBlocks) {
      const before = cssSource.slice(0, index);
      const opens = (before.match(/\{/g) ?? []).length;
      const closes = (before.match(/\}/g) ?? []).length;
      expect(opens - closes, "the unified rule must not sit inside an at-rule").toBe(0);
    }
  });

  it.each(["android", "ios"] as const)(
    "computes four-edge padding on the rail, sidebar, and every panel in the %s shell",
    assertNativePanelPadding,
  );

  it("keeps the Workspace aria-label on the rail component", () => {
    // The stub <aside> in assertNativePanelPadding stands in for
    // WorkspacePanel; this pins the real component to the label the CSS
    // selector keys on.
    const source = readFileSync("src/shell/WorkspacePanel.tsx", "utf8");
    expect(source).toMatch(/<aside[\s\S]{0,600}?aria-label="Workspace"/);
  });

  it("leaves a collapsed rail unpadded, so its starved width stays zero", () => {
    withNativeShell("android", (shell) => {
      const rail = document.createElement("aside");
      rail.setAttribute("aria-label", "Workspace");
      rail.setAttribute("data-collapsed", "true");
      shell.appendChild(rail);
      // The width-0 rail carries data-collapsed (pinned above); the rule
      // must skip it edge for edge or the padding gives it real width.
      expectZeroPadding(rail);
    });
  });

  it("leaves collapsed panels unpadded, so their w-0 width stays zero", () => {
    withNativeShell("android", (shell) => {
      const panel = document.createElement("div");
      panel.dataset.testid = "execution-logs-panel";
      panel.setAttribute("data-collapsed", "");
      shell.appendChild(panel);
      // Closed push panels stay mounted at w-0; with border-box sizing any
      // padding would give them real width — a cutout-sized gap in the
      // layout (the e2e layer asserts the layout width itself stays 0).
      expectZeroPadding(panel);
    });
  });

  it("exempts panels nested inside the already-padded rail", () => {
    withNativeShell("android", (shell) => {
      const rail = document.createElement("aside");
      rail.setAttribute("aria-label", "Workspace");
      const panel = document.createElement("div");
      panel.dataset.testid = "file-viewer";
      rail.appendChild(panel);
      shell.appendChild(rail);
      // The rail already pads all four edges; padding the nested viewer
      // again would double the inset.
      expectZeroPadding(panel);
    });
  });

  it("leaves the peeking sidebar unpadded — the card floats clear of every bar", () => {
    withNativeShell("android", (shell) => {
      const sidebar = document.createElement("div");
      sidebar.className = "conversations-sidebar is-peek";
      shell.appendChild(sidebar);
      // Peek is a floating card inset 8px off every screen edge (md:absolute
      // md:inset-2 p-0); it touches neither bar, and effectiveOpen is true
      // so no data-collapsed saves it — an unguarded rule would override
      // the card's p-0 with cutout-sized padding.
      expectZeroPadding(sidebar);
    });
  });

  it("keeps the is-peek marker on the sidebar component", () => {
    // The CSS guard keys on .is-peek; this pins the class the real component
    // sets while peeking, so a rename can't silently re-pad the card.
    const source = readFileSync("src/shell/Sidebar.tsx", "utf8");
    expect(source).toMatch(/peek\s*&&\s*"is-peek /);
  });

  it("does not double-count app-owned bar footprints", () => {
    expect(nativePanelRule).not.toMatch(/--omnigent-(?:inset|native)-/);
  });
});

/* The stub <aside> suite above proves the CSS side; this suite renders the
 * real WorkspacePanel (content children stubbed at the top of the file) so
 * the attributes the unified rule keys on are asserted on the real DOM. */
describe("index.css native safe-area layout on the rendered WorkspacePanel", () => {
  const shells: HTMLElement[] = [];

  afterEach(() => {
    cleanup();
    for (const shell of shells.splice(0)) shell.remove();
  });

  /** Renders the rail into a native-shell root, returning its <aside>. */
  function renderRail(width: number): HTMLElement {
    const shell = document.createElement("div");
    shell.setAttribute("data-android-native", "");
    document.body.appendChild(shell);
    shells.push(shell);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      createElement(
        TooltipProvider,
        // children arrive as the third argument; the cast satisfies
        // createElement's props typing, which insists they sit in props.
        { delayDuration: 0 } as ComponentProps<typeof TooltipProvider>,
        createElement(WorkspacePanel, {
          conversationId: "conv",
          width,
          handleProps: { tabIndex: 0 },
          rightRailTab: "files",
          onRightRailTabChange: () => {},
          openPanels: [],
          onClosePanel: () => {},
          showFilesPanel: true,
          showGithubTab: false,
          showBrowserTab: false,
          changedCount: 0,
          subagentsWorking: 0,
          agentCount: 1,
          rootSessionId: null,
          selectedFilePath: null,
          openFiles: [],
          openFileViewer: () => {},
          onCloseFile: () => {},
          onShowScopeView: () => {},
          onCommentsOpenChange: () => {},
          openTerminalTab: () => {},
          openTerminals: [],
          selectedTerminalKey: null,
          onCloseTerminal: () => {},
          onCloseTerminals: () => {},
          maximized: false,
          onToggleMaximized: () => {},
          permissionLevel: null,
          filesPanelSort: "recent",
          onSortChange: () => {},
          filesPanelShowHidden: false,
          onShowHiddenChange: () => {},
        }),
      ),
      {
        container: shell,
        // The panel reads session snapshots for its tab labels, and the URL for
        // a space filling the screen.
        wrapper: ({ children }) =>
          createElement(
            MemoryRouter,
            null,
            createElement(QueryClientProvider, { client: queryClient }, children),
          ),
      },
    );
    const rail = shell.querySelector<HTMLElement>('aside[aria-label="Workspace"]');
    expect(rail, "the rail <aside> the CSS selector keys on is gone").not.toBeNull();
    return rail!;
  }

  it("marks the rail collapsed exactly while its inline width is starved to 0", () => {
    // useResizableInlinePanel can clamp the rail to width 0 while AppShell
    // keeps it mounted, and the rail is the only surface in the unified rule
    // with no other collapsed state — without this marker the rule's
    // :not([data-collapsed]) keeps padding a zero-width rail, painting a
    // ghost bg-card strip along the screen edge on native shells.
    expect(renderRail(0).hasAttribute("data-collapsed")).toBe(true);
    expect(renderRail(320).hasAttribute("data-collapsed")).toBe(false);
  });

  it("caps a sliver rail's lateral insets at what its reservation can absorb", () => {
    withStyle(nativePanelRule, () => {
      // 40px reserves less than a typical landscape cutout's inset sum; with
      // uncapped lateral padding the border-box floor would render the rail
      // wider than the width the layout reserved for it.
      const rail = renderRail(40);
      expect(rail.style.width).toBe("40px");
      expect(rail.style.getPropertyValue("--omnigent-reserved-width")).toBe("40px");
      const computed = getComputedStyle(rail);
      // jsdom strips whitespace inside custom-property values; compare bare.
      expect(computed.getPropertyValue("--omnigent-lateral-inset-cap").replace(/\s/g, "")).toBe(
        "calc(var(--omnigent-reserved-width,100000px)/2)",
      );
      expectSafeAreaPadding(rail);
    });
  });
});

/* Regression test for the "table link column collapses to ~2ch" bug.
 *
 * Streamdown styles links with `wrap-anywhere`, which also drops the
 * element's min-content width to one character. Inside its auto-layout
 * table that let a link-only column ("#3090") be squeezed to ~2ch and
 * stack one character per line. index.css narrows links in table cells
 * back to `break-word`; this pins the selector so the override keeps
 * applying to cells only, and never leaks into prose links.
 */
describe("index.css table link wrapping rule", () => {
  const rule = cssBlocks.find(
    ([block]) =>
      block.includes('[data-streamdown="table-cell"]') && /overflow-wrap\s*:/.test(block),
  )?.[0];

  // Derived lazily: a missing rule must fail the assertions below with a
  // readable message, not crash at collection time.
  const selector = selectorOf(rule ?? "");

  it("has the rule this test exists to protect", () => {
    expect(rule, "the table-cell link wrapping rule is gone from index.css").toBeDefined();
    expect(rule).toMatch(/overflow-wrap\s*:\s*break-word/);
  });

  function makeLink(cellAttr: string | null): HTMLElement {
    const host = document.createElement("div");
    if (cellAttr) host.setAttribute("data-streamdown", cellAttr);
    const link = document.createElement("a");
    link.setAttribute("data-streamdown", "link");
    link.className = "wrap-anywhere";
    host.appendChild(link);
    document.body.appendChild(host);
    return link;
  }

  it.each(["table-cell", "table-header-cell"])("targets links inside a %s", (cellAttr) => {
    const link = makeLink(cellAttr);
    expect(link.matches(selector)).toBe(true);
    link.parentElement?.remove();
  });

  it("leaves links outside table cells on Streamdown's wrap-anywhere", () => {
    // Prose links must keep `anywhere` so a bare overlong URL in a
    // paragraph still breaks mid-token instead of overflowing.
    const link = makeLink(null);
    expect(link.matches(selector)).toBe(false);
    link.parentElement?.remove();
  });

  it.each([
    ["inside a table cell", "table-cell", true],
    ["outside a table", null, false],
  ])("treats a PR link drawn with its status %s the same way", (_where, cellAttr, matches) => {
    // A PR link with its status leaves Streamdown's link attribute off, as its color rule
    // would hide the state's, and carries its state instead.
    const link = makeLink(cellAttr);
    link.removeAttribute("data-streamdown");
    link.setAttribute("data-pull-request-state", "open");
    expect(link.matches(selector)).toBe(matches);
    link.parentElement?.remove();
  });
});

/* Pins the table-cell `overflow-wrap: break-word` override so it applies to the cells and never leaks into prose outside a table. */
describe("index.css table cell wrapping rule", () => {
  const rule = (cssSource.match(/[^{}]+\{[^{}]*\}/g) ?? []).find(
    (block) =>
      /\[data-streamdown="table-cell"\],?\s*\n?\s*\[data-streamdown="table-header-cell"\]\s*\{/.test(
        block,
      ) && /overflow-wrap\s*:/.test(block),
  );

  const selector = (rule ?? "")
    .slice(0, rule ? rule.indexOf("{") : 0)
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .trim();

  it("has the rule this test exists to protect", () => {
    expect(rule, "the table-cell wrapping rule is gone from index.css").toBeDefined();
    expect(rule).toMatch(/overflow-wrap\s*:\s*break-word/);
  });

  function makeCell(cellAttr: string): HTMLElement {
    const cell = document.createElement("div");
    cell.setAttribute("data-streamdown", cellAttr);
    document.body.appendChild(cell);
    return cell;
  }

  it.each(["table-cell", "table-header-cell"])("targets the %s itself", (cellAttr) => {
    const cell = makeCell(cellAttr);
    expect(cell.matches(selector)).toBe(true);
    cell.remove();
  });

  it("leaves ordinary prose (outside a table) on the inherited wrap-anywhere", () => {
    const paragraph = document.createElement("p");
    document.body.appendChild(paragraph);
    expect(paragraph.matches(selector)).toBe(false);
    paragraph.remove();
  });

  it("is declared after the link-in-cell rule, consistent with it rather than fighting it", () => {
    const linkRuleIndex = cssSource.indexOf(
      '[data-streamdown="table-cell"], [data-streamdown="table-header-cell"])\n  :is([data-streamdown="link"], [data-pull-request-state])',
    );
    const cellRuleIndex = cssSource.indexOf(rule ?? " ");
    expect(linkRuleIndex).toBeGreaterThan(-1);
    expect(cellRuleIndex).toBeGreaterThan(linkRuleIndex);
  });
});

describe("index.css sidebar canvas", () => {
  const lightCanvasRule = indexCssSource.match(
    /:root:not\(\.dark\) \.conversations-sidebar \{[^}]*\}/,
  )?.[0];
  const darkCanvasRule = indexCssSource.match(
    /\.dark \.omnigent-native-sidebar-surface,[\s\S]*?\.dark \.omnigent-sidebar-panel \{[^}]*\}/,
  )?.[0];
  const lightEdgeRule = cssSource.match(
    /html:not\(\.dark\) \.conversations-sidebar(?::not\(\.is-peek\))? \{[^}]*\}/,
  )?.[0];
  const darkEdgeRule = cssSource.match(/\.dark \.conversations-sidebar \{[^}]*\}/)?.[0];
  const peekBackgroundRule = cssSource.match(
    /:root:not\(\[data-theme\]\) \.conversations-sidebar\.is-peek,[\s\S]*?:root\[data-theme\] \.conversations-sidebar\.is-peek \{[^}]*\}/,
  )?.[0];

  it("uses palette-owned bases in both modes", () => {
    expect(lightCanvasRule).toContain("background: var(--sidebar-background, var(--sidebar))");
    expect(darkCanvasRule).toContain("background-color: var(--sidebar)");
    expect(darkCanvasRule).toContain("background-image: var(--sidebar-surface-image)");
    expect(darkCanvasRule).not.toMatch(/\bbackground\s*:/);
  });

  it("removes the dot-grid layer from both modes", () => {
    expect(cssSource).not.toContain("--sidebar-dot-color");
    expect(lightCanvasRule).not.toContain("radial-gradient");
    expect(darkCanvasRule).not.toContain("radial-gradient");
  });

  it("uses the shared inset shadow with a dark-only right border", () => {
    const shadow = "inset -4px 0 6px -4px rgb(0 0 0 / 5%)";
    expect(lightEdgeRule).toContain(`box-shadow: ${shadow}`);
    expect(darkEdgeRule).toContain(`box-shadow: ${shadow}`);
    expect(lightEdgeRule).toContain("border-right: none");
    expect(darkEdgeRule).toContain("border-right: 1px solid var(--sidebar-edge-border)");
  });

  it("backs floating peek cards in both modes with the opaque card color", () => {
    expect(peekBackgroundRule).toContain(":root[data-theme] .conversations-sidebar.is-peek");
    expect(peekBackgroundRule).toContain("background-color: var(--card-solid)");
  });
});

/** Each top-level rule in `css`: its selector and its whole body, nested rules included. */
function topLevelRules(css: string): { selector: string; body: string }[] {
  // A comment's ";" or braces aren't the stylesheet's.
  const source = css.replace(/\/\*[\s\S]*?\*\//g, "");
  const rules: { selector: string; body: string }[] = [];
  let depth = 0;
  let start = 0;
  let open = 0;
  for (let index = 0; index < source.length; index += 1) {
    const char = source[index];
    if (char === "{") {
      if (depth === 0) open = index;
      depth += 1;
    } else if (char === "}") {
      depth -= 1;
      if (depth === 0) {
        const selector = source.slice(start, open).replace(/\s+/g, " ").trim();
        rules.push({ selector, body: source.slice(open + 1, index) });
        start = index + 1;
      }
    } else if (char === ";" && depth === 0) {
      start = index + 1;
    }
  }
  return rules;
}

describe("index.css floating panes", () => {
  const FLOATING_GATE = "@media (width >= 48rem)";
  const topLevel = topLevelRules(indexCssSource);
  const gates = topLevel.filter((rule) => rule.selector === FLOATING_GATE);
  // The floating rules, read from inside their one width gate.
  const rules = gates.flatMap((gate) => topLevelRules(gate.body));
  // Every rule for exactly this selector, as one body.
  const ruleFor = (selector: string) =>
    rules
      .filter((rule) => rule.selector === selector)
      .map((rule) => rule.body.replace(/\s+/g, " "))
      .join(" ");

  it("gates every floating rule at 48rem alone, in a browser and the desktop app alike", () => {
    expect(gates).toHaveLength(1);
    for (const rule of rules) {
      expect(rule.selector).toContain(".app-shell[data-floating-panes]");
      // `md` is 73.8125rem in a browser and every width in the desktop app: not this gate.
      expect(rule.body).not.toMatch(/@variant|@media/);
    }
    const outside = topLevel.filter(
      (rule) => rule.selector !== FLOATING_GATE && rule.selector.includes("[data-floating-panes]"),
    );
    expect(outside).toEqual([]);
  });

  it("styles a standalone session's panes, not a grid's", () => {
    // A grid portals its workspace sidebar and renders its cells outside the session column.
    const paneRules = rules.filter((rule) =>
      /aside\[aria-label="Workspace"\]|main-terminal-view|chat-conversation-content|> main\[/.test(
        rule.selector,
      ),
    );
    for (const rule of paneRules) {
      for (const selector of rule.selector.split(/,\s*/)) {
        if (selector.includes(".omnigent-sidebar-panel")) continue;
        expect(selector).toContain("[data-main-view");
      }
    }
    // The chat itself is the pane's card.
    const card = ruleFor(
      '.app-shell[data-floating-panes] [data-main-view="chat"] > main[data-session-id]',
    );
    expect(card).toContain("border-radius: var(--radius-lg, 0.5rem)");
    expect(card).toContain("border: 1px solid var(--pane-card-border)");
  });

  it("keeps every control the edge-to-edge layout shows", () => {
    const floating = rules.filter((each) => each.selector.includes("[data-floating-panes]"));
    for (const rule of floating) {
      // Only decoration goes: the header's glass layer, never a control.
      if (!rule.selector.endsWith("::before")) expect(rule.body).not.toMatch(/display:\s*none/);
      expect(rule.selector).not.toMatch(/data-workspace-history|data-right-panel-toggle/);
    }
  });

  it("makes the dark backdrop one surface, measured from the window corner in the sidebar's colors", () => {
    const backdrop = ruleFor(".dark .app-shell[data-floating-panes]");
    expect(backdrop).toContain("background: var(--floating-backdrop-image) !important");
    expect(backdrop).toContain("background-color: var(--sidebar) !important");
    const overBackdrop = ruleFor(
      ".dark .app-shell[data-floating-panes] .omnigent-sidebar-panel:not(.is-peek), .dark .app-shell[data-floating-panes] [data-main-view] .main-terminal-view",
    );
    expect(overBackdrop).toContain("background: none");
    const token = (name: string) =>
      indexCssSource
        .match(new RegExp(`${name}:([^;]*);`))?.[1]
        .replace(/\s+/g, " ")
        .trim();
    // The same layers and colors; only the diagonal's fade is an absolute length: 60% along the
    // sidebar's own diagonal, which a sidebar-sized box puts at 60%.
    expect(token("--sidebar-surface-image")).toBe(
      "linear-gradient(transparent 35%, rgb(255 255 255 / 6%)), linear-gradient(135deg, rgb(255 255 255 / 4%), transparent 60%)",
    );
    expect(token("--floating-backdrop-image")).toBe(
      "linear-gradient(transparent 35%, rgb(255 255 255 / 6%)), linear-gradient( 135deg, rgb(255 255 255 / 4%), transparent calc(0.6 * (var(--app-sidebar-width, 0px) + 100dvh) * 0.7071) )",
    );
  });

  it("paints a split's chat pane on the lone chat card's dark surface", () => {
    const chatSurface = ruleFor(
      '.dark .app-shell[data-floating-panes] [data-main-view="chat"] > main[data-session-id], .dark .app-shell[data-floating-panes] [data-main-view] [data-chat-pane-surface], .dark .app-shell[data-floating-panes] [data-main-view] [data-chat-pane-surface] > [data-chat-pane-body-host]',
    );
    expect(chatSurface).toContain("background: var(--floating-card-canvas)");
  });

  it("sets the cards' canvas on the shell, where the sidebar width it is placed by is known", () => {
    // A token declared on :root would read the width there, where it is never set.
    expect(indexCssSource.match(/--floating-card-canvas:/g)).toHaveLength(1);
    expect(ruleFor(".app-shell[data-floating-panes]")).toContain(
      '--floating-card-canvas: url("./assets/omnigent-center-glow.svg") right center / calc(100% - var(--app-sidebar-width, 0px)) 100% no-repeat fixed, var(--app-shell-bg);',
    );
  });

  it("sits a full-screen workspace on the backdrop, opaque over the chat it covers", () => {
    const maximized =
      '.app-shell[data-floating-panes] [data-main-view] aside[aria-label="Workspace"][data-maximized]';
    expect(ruleFor(maximized)).toContain("border-left-width: 0");
    expect(ruleFor(`:root:not(.dark) ${maximized}`)).toContain(
      "background: var(--sidebar-background, var(--sidebar)) !important",
    );
    const dark = ruleFor(`.dark ${maximized}`);
    expect(dark).toMatch(
      /background-image: var\(--floating-backdrop-image\), linear-gradient\(var\(--sidebar\), var\(--sidebar\)\) !important/,
    );
    expect(dark).toContain("background-attachment: fixed !important");
    expect(dark).toContain("background-color: var(--background) !important");
  });

  it("sizes the top row as the macOS title bar, which keeps window pixels at any zoom", () => {
    expect(ruleFor("html[data-electron-mac] .app-shell[data-floating-panes]")).toContain(
      "--shell-top-row: var(--mac-titlebar-height)",
    );
    expect(ruleFor(".app-shell[data-floating-panes]")).toContain("--shell-top-row: 48px");
  });

  it("keeps the gap above the chat's card when an extension owns the header", () => {
    const hidden = ruleFor(
      '.app-shell[data-floating-panes] [data-main-view="chat"] > main[data-session-id][data-shell-header="hidden"]',
    );
    expect(hidden).toContain("margin-top: var(--pane-gap)");
  });
});

describe("index.css composer and menu surfaces", () => {
  const darkTokens = cssSource.match(/\.dark \{\s*--app-shell-bg:[\s\S]*?\n\}/)?.[0];
  const queuedSurface = cssSource.match(/\.composer-queued-surface \{[^}]*\}/)?.[0];

  it("composes dark elevated surfaces over the opaque app-shell base", () => {
    expect(darkTokens).toContain(
      "--composer-surface-bg: color-mix(in srgb, var(--app-shell-bg) 95%, white)",
    );
    expect(darkTokens).toContain("--menu-surface-bg: var(--composer-surface-bg)");
    expect(darkTokens).not.toContain("--composer-surface-bg: rgb(255 255 255 /");
  });

  it("uses one opaque surface token for queued rows and workspace metadata", () => {
    expect(queuedSurface).toContain("background-color: var(--composer-header-bg)");
    expect(queuedSurface).toContain("background-image: none");
  });
});

describe("index.css md breakpoint", () => {
  it("keeps Tailwind's md breakpoint on the JS mobile breakpoint", () => {
    expect(cssSource).toContain(`--breakpoint-md: ${BREAKPOINT_MD};`);
  });
});

describe("index.css layout variants", () => {
  const variantBlock = (name: string) =>
    indexCssSource.match(new RegExp(String.raw`@custom-variant ${name} \{[\s\S]*?\n\}`))?.[0];

  it("compiles the variants to the desktop-app split, alone and stacked", async () => {
    const dark = indexCssSource.match(/@custom-variant dark [^\n]*/)?.[0];
    const compiler = await compile(
      `${variantBlock("md")}\n${variantBlock("max-md")}\n${dark}\n@tailwind utilities;`,
    );
    const classes = ["dark:hidden", "md:flex", "max-md:hidden", "dark:max-md:block"];
    const css = compiler.build([...classes, "hover:max-md:grid"]).replace(/\s+/g, " ");
    const desktopApp = "[data-desktop-app], [data-desktop-app] *";
    const mobileOnly = (declaration: string) =>
      `@media (width < ${BREAKPOINT_MD}) { &:where(:not(${desktopApp})) { ${declaration} } }`;

    expect(css).toContain(
      String.raw`.md\:flex { @media (width >= ${BREAKPOINT_MD}) { display: flex; } ` +
        `&:where(${desktopApp}) { display: flex; } }`,
    );
    expect(css).toContain(String.raw`.max-md\:hidden { ${mobileOnly("display: none;")} }`);
    expect(css).toContain(
      String.raw`.dark\:max-md\:block { &:is(.dark *) { ${mobileOnly("display: block;")} } }`,
    );
    expect(css).toContain(
      String.raw`.hover\:max-md\:grid { &:hover { @media (hover: hover) { ${mobileOnly("display: grid;")} } } }`,
    );
    // Pins the emitted order, which decides ties between equally specific utilities.
    const positions = classes.map((name) =>
      css.indexOf(`.${name.replaceAll(":", String.raw`\:`)} {`),
    );
    expect(positions).toEqual([...positions].sort((a, b) => a - b));
    expect(positions[0]).toBeGreaterThanOrEqual(0);
  });

  it("routes the touch variant and the touch-target floor through max-md", () => {
    expect(variantBlock("mobile-app")).toMatch(/@variant max-md \{\s*@slot;/);
    expect(indexCssSource).toMatch(/@utility mobile-touch-target \{[^@]*@variant max-md \{/);
  });

  it("keeps raw md media rules for native mobile shells only", () => {
    // A raw width rule skips the desktop-app split, so only rules the desktop app
    // can never match may use one; every other rule goes through the variants.
    expect(rawMdMediaBlocks.length).toBeGreaterThan(0);
    for (const block of rawMdMediaBlocks) {
      const selectors = [
        ...block.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/^ {2}(\S[^{}]*)\{/gm),
      ].flatMap(([, selectorList]) => selectorList.split(/,\n/));
      expect(selectors.length).toBeGreaterThan(0);
      for (const selector of selectors) {
        expect(selector).toMatch(/\[data-(?:ios|android)-native\]/);
      }
    }
  });
});

/* Regression test for the "inline <code> renders at 9.75px" bug.
 *
 * code/kbd/samp/pre carry preflight's `font-size: 1em`, so they inherit their
 * parent's step. Anchoring title ratios to the raw body preference instead of
 * a 16px-equivalent shrinks every step, including nested code.
 */
describe("index.css desktop typography ramp", () => {
  const desktopMap = cssSource.match(
    new RegExp(String.raw`${layoutVariantRule(":root", "md")}[^}]*\}`),
  )?.[0];

  const anchorDivisor = Number(
    desktopMap?.match(
      /--ui-ramp-anchor:\s*calc\(var\(--desktop-ui-font-size\) \* \(16 \/ (\d+)\)\)/,
    )?.[1],
  );

  it("has the ramp block this test exists to protect", () => {
    expect(desktopMap, "the desktop typography mapping is gone from index.css").toBeDefined();
  });

  it("normalizes the preference against the 16px grid the factors assume", () => {
    // The divisor must track the shipped default, or the default size stops
    // landing on the design's steps.
    expect(anchorDivisor).toBe(UI_FONT_SIZE_DEFAULT);
  });

  it.each([
    ["--text-lg", 1.125, 18],
    ["--text-xl", 1.25, 20],
    ["--text-2xl", 1.5, 24],
  ])("scales the %s title step off the anchor, not the raw preference", (token, factor, px) => {
    // Multiplying --desktop-ui-font-size directly is the bug: it is the body
    // step, not the 16px base the ratios were calibrated against.
    expect(desktopMap).toContain(`${token}: calc(var(--ui-ramp-anchor) * ${factor})`);
    // At the default preference the step must land back on the design value.
    expect((UI_FONT_SIZE_DEFAULT * (16 / anchorDivisor) * factor).toFixed(2)).toBe(px.toFixed(2));
  });

  it("keeps the body steps on the raw preference", () => {
    // text-ui/text-base ARE the body step, so they must not be re-anchored.
    expect(desktopMap).toContain("--text-ui: var(--desktop-ui-font-size)");
    expect(desktopMap).toContain("--text-base: var(--desktop-ui-font-size)");
  });
});

/* Captions derive from the raw body preference so they stay 1px smaller
 * at every size the Appearance setting allows. */
describe("index.css body text tokens", () => {
  const desktopMap = cssSource.match(
    new RegExp(String.raw`${layoutVariantRule(":root", "md")}[^}]*\}`),
  )?.[0];
  const mobileMap = cssSource.match(
    new RegExp(String.raw`${layoutVariantRule(":root", "max-md")}[^}]*\}`),
  )?.[0];
  const BODY_LINE_HEIGHT_RATIO = 1.6;
  const CAPTION_LINE_HEIGHT_RATIO = 1.3;

  it("derives the caption step from the body step on desktop", () => {
    expect(desktopMap).toContain("--text-sm: calc(var(--desktop-ui-font-size) - 1px)");
    expect(cssSource).toContain("--text-sm: calc(var(--text-ui) - 1px)");
  });

  it("derives the caption step from the body step on mobile too", () => {
    expect(mobileMap, "the mobile typography mapping is gone from index.css").toBeDefined();
    expect(mobileMap).toContain("--text-sm: calc(var(--mobile-ui-font-size) - 1px)");
    expect(mobileMap).toContain("--text-ui: var(--mobile-ui-font-size)");
    expect(mobileMap).toContain("--text-base: var(--mobile-ui-font-size)");
  });

  /* Contract: a saved Appearance value applies directly on mobile instead of
   * being silently rescaled. */
  describe("mobile branch consumes the font-size preference", () => {
    it("uses the mobile default and aliases the effective body size to the preference", () => {
      expect(mobileMap, "the mobile typography mapping is gone from index.css").toBeDefined();
      expect(mobileMap).toContain(`--desktop-ui-font-size: ${UI_FONT_SIZE_MOBILE_DEFAULT}px`);
      expect(mobileMap).toContain("--mobile-ui-font-size: var(--desktop-ui-font-size)");
      expect(mobileMap).not.toContain("--mobile-ui-font-size: calc(");
    });

    it("keeps the desktop and mobile defaults distinct", () => {
      expect(UI_FONT_SIZE_DEFAULT).toBe(14);
      expect(UI_FONT_SIZE_MOBILE_DEFAULT).toBe(15);
    });

    it("routes inherited body text through the same effective token", () => {
      expect(cssSource).toContain("font-size: var(--mobile-ui-font-size)");
      expect(cssSource).not.toContain("font-size: max(16px, var(--text-ui))");
    });

    it("scales mobile headings from the effective body step", () => {
      expect(mobileMap).toContain("--ui-ramp-anchor: var(--mobile-ui-font-size)");
      expect(mobileMap).toContain("--text-lg: calc(var(--ui-ramp-anchor) * 1.125)");
      expect(mobileMap).toContain("--text-xl: calc(var(--ui-ramp-anchor) * 1.25)");
      expect(mobileMap).toContain("--text-2xl: calc(var(--ui-ramp-anchor) * 1.5)");
    });
  });

  it.each([UI_FONT_SIZE_MIN, UI_FONT_SIZE_DEFAULT, UI_FONT_SIZE_MOBILE_DEFAULT, UI_FONT_SIZE_MAX])(
    "keeps the caption step 1px below the body step at %ipx",
    (px) => {
      for (const [mapping, preference] of [
        [desktopMap, "--desktop-ui-font-size"],
        [mobileMap, "--mobile-ui-font-size"],
      ]) {
        const captionSize = mapping?.match(/--text-sm:\s*([^;]+);/)?.[1];
        expect(captionSize).toBeDefined();
        const resolvedSize = captionSize!.replace(`var(${preference})`, `${px}px`);
        const minified = new TextDecoder().decode(
          transform({
            filename: "caption.css",
            code: new TextEncoder().encode(`.caption { font-size: ${resolvedSize}; }`),
            minify: true,
            targets: TARGETS,
          }).code,
        );
        expect(minified).toContain(`font-size:${px - 1}px`);
      }
    },
  );

  it("aliases the retired text-xs onto the caption step", () => {
    // Left on Tailwind's 0.75rem it would be a hard 12px against the fixed
    // 16px root, silently ignoring the Appearance setting — including in
    // vendor markup (streamdown) this app does not control.
    expect(cssSource).toContain("--text-xs: var(--text-sm)");
    expect(cssSource).toContain("--text-xs--line-height: var(--text-sm--line-height)");
    // And it must NOT be remapped in the layout variants, or the alias is moot.
    expect(desktopMap).not.toContain("--text-xs:");
    expect(mobileMap).not.toContain("--text-xs:");
  });

  it("shares the interface body size with messages across all viewports and input types", () => {
    expect(cssSource.match(/--text-message:\s*[^;]+;/g)).toEqual([
      "--text-message: var(--text-ui);",
    ]);
  });

  it("gives body and caption text their shared unitless line heights", () => {
    // Unitless line heights scale with the selected font size.
    const themeBlock = cssSource.match(/@theme \{[^}]*--text-ui:[^}]*\}/)?.[0];
    expect(themeBlock).toContain(`--text-ui--line-height: ${BODY_LINE_HEIGHT_RATIO}`);
    expect(themeBlock).toContain("--text-message--line-height: var(--text-ui--line-height)");
    expect(themeBlock).toContain(`--text-sm--line-height: ${CAPTION_LINE_HEIGHT_RATIO}`);
  });

  it("retires the duplicate 13px and caption tokens", () => {
    // text-13 duplicated text-ui; text-caption was a dead fixed 12px step.
    expect(cssSource).not.toContain("--text-13:");
    expect(cssSource).not.toContain("--text-caption:");
  });
});

describe("index.css shadow tokens", () => {
  const themeBlock = cssSource.match(/@theme inline \{[^}]*\}/)?.[0].replace(/\s+/g, " ");

  it.each([
    "--shadow-xs: 0 2px 8px -3px rgb(var(--ui-shadow-neutral-rgb) / 0.08)",
    "--shadow-sm: 0 4px 12px -5px rgb(var(--ui-shadow-neutral-rgb) / 0.1)",
    "--shadow-md: 0 5px 16px -6px rgb(var(--ui-shadow-neutral-rgb) / 0.12)",
    "--shadow-lg: 0 6px 20px -8px rgb(var(--ui-shadow-neutral-rgb) / 0.12)",
    "--shadow-xl: 0 10px 32px -13px rgb(var(--ui-shadow-neutral-rgb) / 0.16)",
    "--shadow-dialog: 0 14px 48px -19px rgb(var(--ui-shadow-neutral-rgb) / 0.2)",
    // Aliases repeat their step: tooltip = xs, card and composer = lg, menu = xl.
    "--shadow-tooltip: 0 2px 8px -3px rgb(var(--ui-shadow-neutral-rgb) / 0.08)",
    "--shadow-card: 0 6px 20px -8px rgb(var(--ui-shadow-neutral-rgb) / 0.12)",
    "--shadow-composer: 0 6px 20px -8px rgb(var(--ui-shadow-neutral-rgb) / 0.12)",
    "--shadow-menu: 0 10px 32px -13px rgb(var(--ui-shadow-neutral-rgb) / 0.16)",
  ])("defines %s", (token) => {
    expect(themeBlock).toContain(token);
  });

  it("uses the specified light colors and black dark-mode counterparts", () => {
    expect(cssSource).toMatch(
      /:root \{[^}]*--ui-shadow-neutral-rgb: 0 0 0;[^}]*--ui-shadow-warm-rgb: 60 40 10;/s,
    );
    expect(cssSource).toMatch(
      /\.dark \{[^}]*--ui-shadow-neutral-rgb: 0 0 0;[^}]*--ui-shadow-warm-rgb: 0 0 0;/s,
    );
  });
});

describe("index.css mobile sidebar transparency", () => {
  const mobileRule = cssSource.match(
    new RegExp(
      String.raw`${layoutVariantRule(String.raw`\n\.conversations-sidebar`, "max-md")}[^}]*background:\s*transparent[^}]*\}`,
    ),
  )?.[0];

  it("keeps the drawer canvas transparent over its shared glass layer", () => {
    expect(mobileRule).toBeDefined();
    expect(mobileRule).toMatch(/background:\s*transparent !important/);
  });

  it("overrides the shared canvas after both theme rules", () => {
    const lightPalette = indexCssSource.indexOf(":root:not(.dark) .conversations-sidebar {");
    const darkPalette = indexCssSource.indexOf(".dark .omnigent-native-sidebar-surface,");
    const mobile = indexCssSource.indexOf(mobileRule!);
    expect(lightPalette).toBeGreaterThan(-1);
    expect(darkPalette).toBeGreaterThan(-1);
    expect(mobile).toBeGreaterThan(lightPalette);
    expect(mobile).toBeGreaterThan(darkPalette);
    expect(generatedPaletteCssSource).not.toContain(".conversations-sidebar {");
  });
});

describe("index.css mobile sidebar actions", () => {
  it("does not restore the removed circular glass container", () => {
    expect(cssSource).not.toContain(".sidebar-glass-chip");
  });
});

describe("index.css text selection colors", () => {
  const selectionRule = cssSource.match(/::selection\s*\{([^}]*)\}/)?.[1];

  it("uses dedicated selection tokens instead of subtle sidebar shading", () => {
    expect(selectionRule).toContain("background: var(--selection-background)");
    expect(selectionRule).toContain("color: var(--selection-foreground)");
    expect(selectionRule).not.toContain("--sidebar-active");
    expect(selectionRule).not.toContain("--brand-accent");
    expect(cssSource).not.toContain(".dark ::selection");
  });
});

describe("index.css mobile settings header", () => {
  const headerFadeRule = cssSource.match(
    new RegExp(
      String.raw`${layoutVariantRule(String.raw`\.settings-mobile-header`, "max-md")}\s*&::before \{[^}]*\}`,
    ),
  )?.[0];

  it("keeps settings page titles in the page instead of the header row", () => {
    expect(cssSource).not.toContain(".settings-page-title");
  });

  it("fades the settings header into the page like the session header", () => {
    expect(headerFadeRule, "the mobile settings header rule is gone").toBeDefined();
    expect(headerFadeRule).toContain("height: 80px");
    expect(headerFadeRule).toContain(
      "background: linear-gradient(to bottom, var(--background) 0 48px, transparent 80px)",
    );
  });
});

describe("index.css electron-mac window drag region", () => {
  const dragRule = cssBlocks
    .map(([block]) => block)
    .find((block) => selectorOf(block) === "html[data-electron-mac] .electron-drag-strip");
  const controlsRule = cssBlocks
    .map(([block]) => block)
    .find(
      (block) =>
        selectorOf(block).replace(/\s+/g, " ").startsWith("html[data-electron-mac] :is(") &&
        block.includes("-webkit-app-region: no-drag"),
    );
  let dragSelector: string;
  let controlsSelector: string;

  beforeAll(() => {
    expect(dragRule, "expected the macOS window drag-strip rule").toBeDefined();
    expect(controlsRule, "expected the macOS interactive-control exclusions").toBeDefined();
    dragSelector = selectorOf(dragRule!);
    controlsSelector = selectorOf(controlsRule!);
  });

  // The mac shell marks <html> at boot (applyMacElectronShellAttribute).
  const root = document.documentElement;
  const markMacShell = () => root.setAttribute("data-electron-mac", "true");
  const unmarkMacShell = () => root.removeAttribute("data-electron-mac");

  afterEach(() => {
    cleanup();
    unmarkMacShell();
  });

  it("scopes the no-drag exclusions without :has() so DOM edits stay cheap", () => {
    // `html:has(...)` restyles the whole page on DOM mutations, e.g. every
    // keystroke in a controlled textarea.
    expect(controlsSelector).not.toContain(":has(");
  });

  it("anchors no descendant selector on a root :has() so DOM edits stay cheap", () => {
    const parenthesized = String.raw`\((?:[^()]|\([^()]*\))*\)`;
    const compoundTail = String.raw`(?:\[[^\]]*\]|:[\w-]+(?:${parenthesized})?)*`;
    const rootHasWithDescendant = new RegExp(
      String.raw`(?<![\w.#-])(?:html|body|:root)${compoundTail}:has${parenthesized}${compoundTail}` +
        String.raw`(?:\s*[>+~]\s*|\s+)[^\s{,)]`,
    );
    for (const selector of [
      "html[data-electron-mac]:has([data-fullscreen-overlay]) .actions {",
      "html:has(:not(.x)) .y {",
      "html:has(.x)[data-a]>.y {",
    ]) {
      expect(selector).toMatch(rootHasWithDescendant);
    }
    expect("html:has(.x), .y {").not.toMatch(rootHasWithDescendant);
    const uncommentedCss = cssSource.replace(/\/\*[\s\S]*?\*\//g, "");
    expect(uncommentedCss).not.toMatch(rootHasWithDescendant);
  });

  it("covers the full width and height of the desktop header", () => {
    expect(dragRule).toContain("inset: 0 0 auto 0");
    expect(dragRule).toContain("height: var(--mac-titlebar-height)");
    expect(dragRule).toContain("-webkit-app-region: drag");
  });

  it.each<[string, ComponentProps<"div">]>([
    ["a", {}],
    ["button", {}],
    ["input", {}],
    ["textarea", {}],
    ["select", {}],
    ["iframe", {}],
    ["video", {}],
    ["audio", {}],
    ["label", {}],
    ["summary", {}],
    ["div", { tabIndex: 0 }],
    ["span", { tabIndex: 1 }],
    ["div", { className: "no-drag" }],
    ["div", { role: "button" }],
    ["div", { role: "link" }],
    ["div", { role: "tab" }],
    ["div", { role: "separator" }],
    ["div", { role: "menuitem" }],
    ["div", { role: "menuitemcheckbox" }],
    ["div", { role: "menuitemradio" }],
    ["div", { role: "combobox" }],
    ["div", { role: "option" }],
    ["div", { role: "radio" }],
    ["div", { role: "checkbox" }],
    ["div", { role: "switch" }],
    ["div", { role: "slider" }],
    ["div", { role: "listbox" }],
    ["div", { role: "textbox" }],
    ["div", { role: "searchbox" }],
    ["div", { role: "spinbutton" }],
    ["div", { role: "menu" }],
    ["div", { role: "dialog" }],
    ["div", { role: "tooltip" }],
    ["div", { contentEditable: true }],
  ])("keeps %s %j interactive inside the drag band", (tag, props) => {
    markMacShell();
    const { container } = render(createElement("div", {}, createElement(tag, props)));
    const control = container.firstElementChild!.firstElementChild!;
    expect(control.matches(controlsSelector)).toBe(true);
    unmarkMacShell();
    expect(control.matches(controlsSelector)).toBe(false);
  });

  it.each(["", "plaintext-only", "TRUE", "True", "PLAINTEXT-ONLY", "PlainText-Only"])(
    "excludes contenteditable=%j from dragging",
    (value) => {
      markMacShell();
      const { container } = render(createElement("div", {}, createElement("div")));
      const control = container.firstElementChild!.firstElementChild!;
      control.setAttribute("contenteditable", value);
      expect(control.matches(controlsSelector)).toBe(true);
    },
  );

  it.each(["menu", "dialog", "tooltip"])("excludes portaled %s containers", (role) => {
    markMacShell();
    const { container, getByRole } = render(
      createElement(
        "div",
        { className: "app-shell" },
        createPortal(createElement("div", { role }), document.body),
      ),
    );
    const shell = container.firstElementChild!;
    const overlay = getByRole(role);
    expect(shell.contains(overlay)).toBe(false);
    expect(overlay.matches(controlsSelector)).toBe(true);
    unmarkMacShell();
    expect(overlay.matches(controlsSelector)).toBe(false);
  });

  it("keeps unfocusable and noneditable content draggable unless explicitly opted out", () => {
    markMacShell();
    const { container } = render(
      createElement(
        "div",
        {},
        createElement("span", { tabIndex: -1 }),
        createElement("span", { contentEditable: false }),
      ),
    );
    const shell = container.firstElementChild!;
    expect(shell.firstElementChild!.matches(controlsSelector)).toBe(false);
    expect(shell.lastElementChild!.matches(controlsSelector)).toBe(false);
    shell.firstElementChild!.classList.add("no-drag");
    expect(shell.firstElementChild!.matches(controlsSelector)).toBe(true);
  });

  it("leaves noninteractive title-bar space draggable and other platforms unchanged", () => {
    markMacShell();
    const { container } = render(
      createElement(
        "div",
        {},
        createElement("div", { className: "electron-drag-strip" }),
        createElement("span", {}, "Session title"),
      ),
    );
    const shell = container.firstElementChild!;
    const strip = shell.firstElementChild!;
    expect(strip.matches(dragSelector)).toBe(true);
    expect(shell.lastElementChild!.matches(controlsSelector)).toBe(false);
    unmarkMacShell();
    expect(strip.matches(dragSelector)).toBe(false);
  });
});

describe("index.css shared UI font smoothing", () => {
  const SMOOTHING_DECL = /-webkit-font-smoothing\s*:\s*antialiased/;
  const smoothingRules = cssBlocks
    .map(([block]) => block)
    .filter((block) => /-webkit-font-smoothing\s*:/.test(block));

  it("antialiases text across browsers and native shells", () => {
    expect(smoothingRules.map(selectorOf)).toEqual(["html"]);
    expect(smoothingRules[0]).toMatch(SMOOTHING_DECL);
  });

  it("keeps the declaration through build minification", () => {
    const minified = new TextDecoder().decode(
      transform({
        filename: "index.css",
        code: new TextEncoder().encode(indexCssSource),
        minify: true,
        targets: TARGETS,
      }).code,
    );
    const rootRules = [...minified.matchAll(/(?:^|\})html\{([^}]*)\}/g)].map(([, body]) => body);
    expect(rootRules.some((body) => /-webkit-font-smoothing:antialiased/.test(body))).toBe(true);
  });
});

/* On the macOS desktop shell the window's top strip carries the OS traffic
 * lights plus persistent sidebar actions. The wordmark and Search occupy the
 * row below while the sidebar is open; Search joins the title-bar actions when
 * collapsed. Asserted at the CSS level because the lights are painted by macOS
 * OUTSIDE the page, so no DOM test (and no page screenshot) can see them.
 */
describe("index.css electron-mac sidebar header", () => {
  const sidebarRule = cssSource.match(
    /\[data-electron-mac\] \.conversations-sidebar \{[^}]*\}/,
  )?.[0];
  const headerRowRule = cssSource.match(
    /\[data-electron-mac\] \.sidebar-header-row \{[^}]*\}/,
  )?.[0];
  const inSidebarActionsRule = cssSource.match(
    /\[data-electron-mac\] \.conversations-sidebar \[data-testid="sidebar-header-actions"\] \{[^}]*\}/,
  )?.[0];
  const stripActionsRule = cssSource.match(
    /\[data-electron-mac\] \.electron-sidebar-header-actions \{(?:[^{}]|\{[^{}]*\})*\}/,
  )?.[0];
  const settingsHeaderRule = cssSource.match(
    /\[data-electron-mac\] \.settings-sidebar-header \{[^}]*\}/,
  )?.[0];
  const chatHeaderToggleRule = cssSource.match(
    /\[data-electron-mac\] \.chat-header-sidebar-toggle \{[^}]*\}/,
  )?.[0];
  const peekCardRule = cssSource.match(
    /\[data-electron-mac\] \.conversations-sidebar\.is-peek \{[^}]*\}/,
  )?.[0];
  const peekHeaderRowRule = cssSource.match(
    /\[data-electron-mac\] \.conversations-sidebar\.is-peek \.sidebar-header-row \{[^}]*\}/,
  )?.[0];

  it("starts the sidebar at the window's top edge (no empty strip above it)", () => {
    // Was 2.25rem, which left the band of blank canvas this change removes.
    expect(sidebarRule).toContain("margin-top: 0");
  });

  it("keeps the brand mark visible below the title bar", () => {
    expect(cssSource).not.toMatch(/\[data-electron-mac\] \.sidebar-brand \{[^}]*display:\s*none/);
  });

  it("reserves the drag band above a normal-height brand row", () => {
    expect(headerRowRule).toContain("height: calc(var(--mac-titlebar-height) + 3rem)");
    expect(headerRowRule).toContain("padding: var(--mac-titlebar-height) 1rem 0");
  });

  it("hides the sidebar's own cluster in favour of the title-bar copy", () => {
    // The AppShell copy is the one that renders on mac; two visible clusters
    // would be a duplicated control.
    expect(inSidebarActionsRule).toContain("display: none");
  });

  it("scopes that hide to the sidebar so it cannot match the AppShell copy", () => {
    // Without the .conversations-sidebar qualifier this selector would also hit
    // the title-bar cluster and hide the icons entirely on mac.
    expect(inSidebarActionsRule).toContain(".conversations-sidebar");
  });

  it("pins the title-bar cluster beside the lights, independent of the sidebar", () => {
    // Positioned against the app shell, NOT inside the sidebar — that is what
    // keeps the icons in place while the sidebar collapses (md:w-0 +
    // overflow-hidden + inert) or peeks (floating card at inset-2).
    expect(stripActionsRule).toContain("position: absolute");
  });

  it("stacks the cluster above the sidebar so it is actually painted", () => {
    // Regression guard: the sidebar is a positioned sibling at z-index 50 with
    // an OPAQUE gradient background, so any lower layer leaves the buttons
    // measuring correctly in the DOM while being invisible on screen — a bug no
    // geometry assertion catches. Must clear 50.
    const z = stripActionsRule?.match(/z-index:\s*(\d+)/)?.[1];
    expect(z, "cluster needs an explicit z-index").toBeDefined();
    expect(Number(z)).toBeGreaterThan(50);
  });

  it("hides the chat header's duplicate open-sidebar button", () => {
    // The title-bar toggle is present in every state and carries the same
    // dwell-to-peek, so the chat header's copy would be a second, lower, offset
    // instance of one control.
    expect(chatHeaderToggleRule).toContain("display: none");
  });

  it("floats the peek card below the title-bar controls", () => {
    expect(peekCardRule).toContain("top: calc(var(--mac-titlebar-height) + 0.5rem)");
  });

  it("drops the header row inside the peek card", () => {
    // The peek card already clears the title bar, so its content starts
    // against its own top padding without another reserved header row.
    expect(peekHeaderRowRule).toContain("display: none");
  });

  it("keeps Collapse by the lights and docks Back/Forward at the sidebar's edge", () => {
    // The toggle comes first in the DOM, so nothing reorders the cluster.
    expect(stripActionsRule).not.toMatch(/order:/);
    expect(cssSource).toMatch(
      /\.app-shell\[data-sidebar-open\]\s+\.electron-sidebar-header-actions\s+\[data-testid="history-navigation-buttons"\]\s*\{[^}]*margin-left:\s*auto/,
    );
  });

  it("pushes the settings sidebar's Back row below the lights", () => {
    // /settings swaps the header row out entirely; without this its Back row
    // would sit underneath the window controls.
    expect(settingsHeaderRule).toContain("padding-top: calc(var(--mac-titlebar-height) + 0.5rem)");
  });

  it("keeps the title-bar cluster and header rows at every window width", () => {
    // Electron's 720px minimum is below md, but the desktop app keeps the desktop
    // layout there, so no mac shell rule may depend on the window width.
    expect(indexCssSource).not.toMatch(
      /html\[data-electron-mac\][^{}]*\{\s*@(?:variant (?:max-)?md\b|media [^{]*width)/,
    );
    for (const block of rawMdMediaBlocks) expect(block).not.toContain("[data-electron-mac]");
    // The cluster steps aside only while a full-window view covers the app.
    const clusterHidingSelectors = cssBlocks
      .map(([block]) => block.replace(/\/\*[\s\S]*?\*\//g, ""))
      .filter((block) => /\.electron-sidebar-header-actions \{\s*display: none;/.test(block))
      .map((block) => block.slice(0, block.indexOf("{")).trim());
    expect(clusterHidingSelectors).toEqual([
      "html[data-electron-mac][data-fullscreen-overlay-open] .electron-sidebar-header-actions",
    ]);
  });

  it("keeps every header rule scoped to the desktop shell", () => {
    // A browser tab has no window controls to align to, so none of this may
    // apply there. Every SELECTOR mentioning these classes must carry the
    // [data-electron-mac] scope somewhere ahead of the class — not necessarily
    // immediately before it, since some are qualified further (e.g.
    // `[data-electron-mac] .conversations-sidebar.is-peek .sidebar-header-row`).
    // Selectors are checked whole so a leaked unscoped rule still fails.
    const selectorsInSource = [...cssSource.matchAll(/(^|\})\s*([^{}]+?)\s*\{/g)].map((m) => m[2]);
    for (const cls of [
      ".sidebar-header-row",
      ".settings-sidebar-header",
      ".electron-sidebar-header-actions",
      ".chat-header-sidebar-toggle",
    ]) {
      const mentioning = selectorsInSource.filter((sel) => sel.includes(cls));
      expect(mentioning.length, `${cls} should appear in at least one rule`).toBeGreaterThan(0);
      for (const sel of mentioning) {
        expect(sel, `${cls} must always be [data-electron-mac]-scoped`).toContain(
          "[data-electron-mac]",
        );
      }
    }
  });
});

/* Regression test for the "maximized rail tabs float in the middle when the
 * sidebar is reopened" bug on the macOS desktop shell.
 *
 * A maximized workspace rail breaks out to the window's top-left corner, so its
 * tab strip is padded 10.5rem to clear the traffic lights and the title-bar
 * cluster. Maximizing normally collapses the sidebar, but the user can reopen
 * it (⌘⌥[ / the title-bar toggle) over the still-maximized rail. The sidebar
 * (z above the rail) then covers that corner — the lights sit over IT, and the
 * strip starts to the sidebar's right with nothing to clear — so the clearance
 * must drop, or the padding shoves the tabs into the middle. The rule keys off
 * `data-sidebar-open` on the app shell (set by AppShell) under the
 * `data-electron-mac` root (set on <html> at boot); asserted at
 * the CSS level because the lights are painted by macOS OUTSIDE the page, so no
 * DOM test or screenshot can see them. This selector IS the alignment.
 */
describe("index.css maximized workspace rail traffic-light clearance", () => {
  const rule = (cssSource.match(/[^{}]+\{[^{}]*\}/g) ?? []).find(
    (block) => block.includes(".workspace-tab-strip") && /padding-left/.test(block),
  );
  const selector = (rule ?? "")
    .slice(0, rule ? rule.indexOf("{") : 0)
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .trim();

  afterEach(() => document.documentElement.removeAttribute("data-electron-mac"));

  function makeStrip(macShell: boolean, shellAttrs: Record<string, string> = {}): HTMLElement {
    if (macShell) document.documentElement.setAttribute("data-electron-mac", "true");
    const shell = document.createElement("div");
    shell.className = "app-shell";
    for (const [k, v] of Object.entries(shellAttrs)) shell.setAttribute(k, v);
    const rail = document.createElement("aside");
    rail.setAttribute("aria-label", "Workspace");
    rail.setAttribute("data-maximized", "true");
    const strip = document.createElement("div");
    strip.className = "workspace-tab-strip";
    rail.appendChild(strip);
    shell.appendChild(rail);
    document.body.appendChild(shell);
    return strip;
  }

  it("has the clearance rule this test exists to protect", () => {
    expect(rule, "the maximized rail tab-strip padding rule is gone from index.css").toBeDefined();
    expect(rule).toContain("padding-left: var(--mac-header-actions-clearance)");
  });

  it("clears the same width as the chat header, which sits under the same cluster", () => {
    expect(cssSource).toMatch(
      /\.traffic-light-clearance \{\s*padding-left: var\(--mac-header-actions-clearance\);/,
    );
    expect(cssSource).toContain(
      "--mac-header-actions-clearance: calc(var(--mac-traffic-light-width) + 6.75rem);",
    );
  });

  it("clears the lights on the mac shell while the sidebar is collapsed", () => {
    const strip = makeStrip(true);
    expect(strip.matches(selector)).toBe(true);
    strip.closest(".app-shell")?.remove();
  });

  it("drops the clearance once the sidebar is reopened over the maximized rail", () => {
    // The exact bug: sidebar open covers the window corner, so the 10.5rem
    // padding has nothing to clear and would push the tabs into the middle.
    const strip = makeStrip(true, { "data-sidebar-open": "true" });
    expect(strip.matches(selector)).toBe(false);
    strip.closest(".app-shell")?.remove();
  });

  it("never clears in a plain browser (no lights to avoid)", () => {
    const strip = makeStrip(false);
    expect(strip.matches(selector)).toBe(false);
    strip.closest(".app-shell")?.remove();
  });
});

describe("index.css native conversation breadcrumb", () => {
  it("does not hide the parent-session link on iOS/Android native shells", () => {
    // Native chrome is a server switcher, not session back. A blanket
    // `.conversation-breadcrumb { display: none }` would also drop the only
    // in-header climb-out of a sub-agent (native back is off; edge-pan opens
    // the sidebar). Folder / title / sub-agent may hide; the parent link must
    // stay.
    const blanket = cssSource.match(
      /\[data-ios-native\] \.conversation-breadcrumb\s*,\s*\[data-android-native\] \.conversation-breadcrumb\s*\{[^}]*display:\s*none/,
    );
    expect(blanket).toBeNull();
    expect(cssSource).toMatch(
      /\[data-ios-native\][\s\S]*breadcrumb-parent-link[\s\S]*\[data-android-native\][\s\S]*breadcrumb-parent-link/,
    );
  });
});

describe("index.css native safe-area insets for mobile overlays", () => {
  // The `fixed inset-0` overlays cover the whole screen on a phone, status bar
  // and home indicator included, so each one needs the safe-area padding. The
  // Shells drawer once missed it (the rule listed drawers by `data-testid` and
  // its id was never added), putting the title and Close button under the
  // dynamic island with no way to dismiss the panel. Selecting the shared
  // `.mobile-panel-drawer` class covers every drawer built from
  // `MobilePanelDrawer`, present and future.
  // Balance-aware slice instead of `[^)]*`: a selector in this list may well
  // grow a functional pseudo-class (`:not(...)`), which a naive capture would
  // truncate at its first `)` — silently dropping selectors from the assertions
  // below.
  const rule = extractInsetRule(cssSource);

  it("has the inset rule this test exists to protect", () => {
    expect(rule).not.toBeNull();
    expect(rule?.body).toContain("padding-top: var(--omnigent-safe-top)");
    expect(rule?.body).toContain("padding-bottom: var(--omnigent-safe-bottom)");
  });

  it.each([
    ".conversations-sidebar",
    '[data-testid="file-viewer"]',
    '[data-testid="files-panel-drawer"]',
    '[data-testid="terminals-panel"]',
    ".mobile-panel-drawer",
  ])("insets %s", (selector) => {
    expect(rule?.selectors).toContain(selector);
  });
});

/**
 * Slice the native safe-area inset rule out of the CSS source.
 *
 * Walks parens/braces so a selector containing `)` (e.g. `:not(...)`) can't
 * truncate the selector list, and returns the selector text and declaration
 * body separately. `null` when the rule is gone (a real failure, not a silent
 * pass).
 */
function extractInsetRule(css: string): { selectors: string; body: string } | null {
  // The native prefix appears on several rules; the inset rule is the one whose
  // subject is an `:is(...)` selector list.
  const match = /:is\(\[data-ios-native\], \[data-android-native\]\)\s*:is\(/.exec(css);
  if (match === null) return null;
  let depth = 1; // the `:is(` the match ends on
  let i = match.index + match[0].length;
  for (; i < css.length; i += 1) {
    if (css[i] === "(") depth += 1;
    else if (css[i] === ")") {
      depth -= 1;
      if (depth === 0) break;
    }
  }
  if (depth !== 0) return null;
  const selectors = css.slice(match.index + match[0].length, i);
  const bodyStart = css.indexOf("{", i);
  const bodyEnd = css.indexOf("}", bodyStart);
  if (bodyStart === -1 || bodyEnd === -1) return null;
  return { selectors, body: css.slice(bodyStart + 1, bodyEnd) };
}

// The lights are painted outside the page, so the corner pane row's room for them is pinned here.
describe("index.css pane strip window-corner inset", () => {
  const blocks = (cssSource.match(/[^{}]+\{[^{}]*\}/g) ?? []).map((block) =>
    block.replace(/\/\*[\s\S]*?\*\//g, "").trim(),
  );
  const ruleFor = (selector: string) =>
    blocks.find((block) => block.slice(0, block.indexOf("{")).trim().endsWith(selector));

  it("is hidden by default and shown on the Mac with the sidebar closed, clearing the header's room", () => {
    expect(ruleFor(".pane-strip-window-inset")).toContain("display: none");
    const shown = ruleFor(
      "html[data-electron-mac] .app-shell:not([data-sidebar-open]) .pane-strip-window-inset",
    );
    expect(shown).toContain("display: block");
    expect(shown).toContain("width: var(--mac-header-actions-clearance)");
  });

  it("makes a row under the title bar as tall as the title bar, as the chat body's offset reads it", () => {
    const macRoot = blocks.filter(
      (block) => block.slice(0, block.indexOf("{")).trim() === "html[data-electron-mac]",
    );
    expect(macRoot.join("\n")).toContain("--pane-window-top-row: var(--mac-titlebar-height)");
    expect(
      ruleFor("html[data-electron-mac] [data-pane-strip][data-pane-strip-title-bar-row]"),
    ).toContain("height: var(--pane-window-top-row)");
  });
});

describe("space Create session dimming", () => {
  const rule = topLevelRules(indexCssSource).find((candidate) =>
    candidate.selector.includes("[data-space-session-scrim]"),
  );

  it("drops the sidebar under the dimming only while the root is marked", () => {
    // The sidebar carries z-50 on desktop, above the menu's z-49 scrim; without this it stays
    // bright while everything else dims. A :has() over the page would restyle it on every
    // DOM change, so the menu marks the root instead.
    expect(rule?.selector).not.toContain(":has(");
    const sidebar = document.createElement("aside");
    sidebar.className = "conversations-sidebar";
    sidebar.style.position = "relative";
    document.body.appendChild(sidebar);
    const root = document.documentElement;
    withStyle(
      `.conversations-sidebar { z-index: 50; }\n${rule?.selector} { ${rule?.body} }`,
      () => {
        expect(getComputedStyle(sidebar).zIndex).toBe("50");
        root.setAttribute("data-space-session-scrim", "");
        expect(getComputedStyle(sidebar).zIndex).toBe("auto");
        root.removeAttribute("data-space-session-scrim");
        expect(getComputedStyle(sidebar).zIndex).toBe("50");
      },
    );
    sidebar.remove();
  });
});

/** The body of the first top-level `selector {` rule in index.css, up to its closing brace. */
function topLevelRuleBody(selector: string): string {
  const start = indexCssSource.indexOf(`\n${selector} {\n`);
  if (start === -1) return "";
  const end = indexCssSource.indexOf("\n}\n", start);
  return indexCssSource.slice(start, end);
}

describe("named status hues", () => {
  // Every `status-<hue>` the app's sources name, such as merged pull requests' purple.
  const usedHues = new Set(
    (readdirSync("src", { recursive: true }) as string[])
      .filter((file) => /\.(tsx?|css)$/.test(file) && !/\.test\.|(^|\/)index\.css$/.test(file))
      .flatMap((file) => [
        ...readFileSync(`src/${file}`, "utf8").matchAll(
          /\b(?:text|bg|border|fill|stroke|ring|outline|decoration|from|to|via)-status-([a-z]+)\b|var\(--status-([a-z]+)\)/g,
        ),
      ])
      .map((match) => match[1] ?? match[2]!),
  );

  it("finds the hues the pull request states use", () => {
    expect([...usedHues]).toEqual(expect.arrayContaining(["green", "red", "purple"]));
  });

  it.each([...usedHues])("defines %s for light and dark, with its utility color", (hue) => {
    expect(indexCssSource).toContain(`--color-status-${hue}: var(--status-${hue});`);
    expect(topLevelRuleBody(":root")).toMatch(new RegExp(`--status-${hue}: [^;]+;`));
    expect(topLevelRuleBody(".dark")).toMatch(new RegExp(`--status-${hue}: [^;]+;`));
  });
});
