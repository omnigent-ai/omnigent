// The design kit a space frame gets: its stylesheet, and the values of its tokens read from the
// app's own theme. Values are read, not copied, so the frame keeps matching the host when the
// palette or the scheme changes.

import type { SpaceTheme } from "./spaceProtocol";

export type { SpaceTheme } from "./spaceProtocol";

/**
 * The kit's stylesheet, which the host injects into every frame. Nothing in it applies to a page
 * that does not ask: tokens are custom properties and components are classes, and `.omni-page` is
 * the one page-level rule. The `:root` block holds fallbacks used until the host sends live values.
 * Keep it free of backticks, `${`, and backslashes.
 */
export const SPACE_DESIGN_KIT_CSS = `
:root {
  --omni-scheme: light;
  --omni-bg: Canvas;
  --omni-surface: Canvas;
  --omni-surface-inset: color-mix(in srgb, CanvasText 6%, Canvas);
  --omni-hover: color-mix(in srgb, CanvasText 8%, Canvas);
  --omni-text: CanvasText;
  --omni-text-muted: GrayText;
  --omni-link: LinkText;
  --omni-border: color-mix(in srgb, CanvasText 16%, Canvas);
  --omni-input-border: GrayText;
  --omni-action: CanvasText;
  --omni-on-action: Canvas;
  --omni-accent: Highlight;
  --omni-ring: Highlight;
  --omni-danger: CanvasText;
  --omni-on-danger: Canvas;
  --omni-success: CanvasText;
  --omni-warning: CanvasText;
  --omni-info: CanvasText;
  --omni-radius: 0.5rem;
  --omni-font: system-ui, sans-serif;
  --omni-ui-font-size: 14px;
}

.omni-page {
  box-sizing: border-box;
  min-height: 100vh;
  margin: 0;
  padding: 1rem;
  background: var(--omni-bg);
  color: var(--omni-text);
  color-scheme: var(--omni-scheme);
  font-family: var(--omni-font);
  font-size: var(--omni-ui-font-size);
  line-height: 1.5;
}

.omni-page *,
.omni-page *::before,
.omni-page *::after {
  box-sizing: border-box;
}

.omni-page [hidden] {
  display: none !important;
}

.omni-stack {
  display: flex;
  flex-direction: column;
  gap: 0.75em;
}

.omni-cluster {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5em;
}

.omni-title {
  margin: 0;
  font-size: 1.25em;
  font-weight: 600;
  line-height: 1.3;
}

.omni-subtle {
  margin: 0;
  font-size: 0.875em;
  color: var(--omni-text-muted);
}

.omni-link {
  color: var(--omni-link);
  text-decoration: underline;
  text-underline-offset: 0.2em;
}

.omni-card {
  padding: 1em 1.125em;
  background: var(--omni-surface);
  color: var(--omni-text);
  border: 1px solid var(--omni-border);
  border-radius: var(--omni-radius);
}

.omni-list {
  margin: 0;
  padding: 0;
  list-style: none;
  overflow: hidden;
  background: var(--omni-surface);
  color: var(--omni-text);
  border: 1px solid var(--omni-border);
  border-radius: var(--omni-radius);
}

.omni-row {
  display: flex;
  align-items: center;
  gap: 0.75em;
  min-height: 2.5em;
  padding: 0.5em 0.75em;
  color: var(--omni-text);
}

.omni-row + .omni-row {
  border-top: 1px solid var(--omni-border);
}

.omni-row:not(.omni-working):hover {
  background: var(--omni-hover);
}

.omni-row__main {
  flex: 1 1 auto;
  min-width: 0;
  overflow-wrap: anywhere;
}

.omni-row__end {
  display: flex;
  flex: none;
  align-items: center;
  gap: 0.5em;
}

.omni-list:empty {
  display: none;
}

.omni-empty {
  padding: 2em 1em;
  text-align: center;
  color: var(--omni-text-muted);
  border: 1px dashed var(--omni-border);
  border-radius: var(--omni-radius);
}

.omni-badge {
  display: inline-flex;
  align-items: center;
  gap: 0.4em;
  padding: 0.1em 0.55em;
  white-space: nowrap;
  font-size: 0.8125em;
  line-height: 1.6;
  color: var(--omni-text);
  background: var(--omni-surface-inset);
  border: 1px solid var(--omni-border);
  border-radius: 999px;
}

.omni-badge::before {
  content: "";
  flex: none;
  width: 0.5em;
  height: 0.5em;
  border-radius: 50%;
  background: var(--omni-text-muted);
}

.omni-badge--success::before {
  background: var(--omni-success);
}

.omni-badge--warning::before {
  background: var(--omni-warning);
}

.omni-badge--danger::before {
  background: var(--omni-danger);
}

.omni-badge--info::before {
  background: var(--omni-info);
}

.omni-button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.4em;
  min-height: 2.25em;
  padding: 0.35em 0.85em;
  font: inherit;
  font-weight: 500;
  line-height: 1.2;
  white-space: nowrap;
  user-select: none;
  cursor: pointer;
  color: var(--omni-text);
  background: var(--omni-surface);
  border: 1px solid transparent;
  border-radius: var(--omni-radius);
}

.omni-button--primary {
  color: var(--omni-on-action);
  background: var(--omni-action);
  border-color: var(--omni-action);
}

.omni-button--primary:hover:enabled {
  background: color-mix(in srgb, var(--omni-action) 88%, var(--omni-text));
}

.omni-button--secondary {
  color: var(--omni-text);
  background: var(--omni-surface);
  border-color: var(--omni-input-border);
}

.omni-button--secondary:hover:enabled {
  background: var(--omni-hover);
}

.omni-button--danger {
  color: var(--omni-on-danger);
  background: var(--omni-danger);
  border-color: var(--omni-danger);
}

.omni-button--danger:hover:enabled {
  background: color-mix(in srgb, var(--omni-danger) 88%, var(--omni-text));
}

.omni-button:focus-visible,
.omni-input:focus-visible,
.omni-textarea:focus-visible {
  outline: 2px solid var(--omni-ring);
  outline-offset: 2px;
}

.omni-button:disabled,
.omni-button[aria-disabled="true"] {
  cursor: not-allowed;
  opacity: 0.5;
}

.omni-button[aria-busy="true"] {
  cursor: progress;
}

.omni-button[aria-busy="true"]::before,
.omni-spinner {
  content: "";
  flex: none;
  display: inline-block;
  width: 0.9em;
  height: 0.9em;
  border: 2px solid currentColor;
  border-right-color: transparent;
  border-radius: 50%;
}

.omni-working {
  display: flex;
  align-items: center;
  gap: 0.5em;
  min-height: 2.25em;
  font-size: 0.875em;
  color: var(--omni-text-muted);
}

.omni-input,
.omni-textarea {
  display: block;
  width: 100%;
  min-height: 2.25em;
  padding: 0.4em 0.6em;
  font: inherit;
  color: var(--omni-text);
  background: var(--omni-bg);
  border: 1px solid var(--omni-input-border);
  border-radius: var(--omni-radius);
}

.omni-textarea {
  min-height: 5em;
  resize: vertical;
}

.omni-input::placeholder,
.omni-textarea::placeholder {
  color: var(--omni-text-muted);
  opacity: 1;
}

.omni-input[aria-invalid="true"],
.omni-textarea[aria-invalid="true"] {
  border-color: var(--omni-danger);
}

.omni-input:disabled,
.omni-textarea:disabled {
  cursor: not-allowed;
  opacity: 0.5;
}

.omni-error:empty {
  display: none;
}

.omni-error {
  margin: 0;
  padding-left: 0.6em;
  border-left: 3px solid var(--omni-danger);
  color: var(--omni-danger);
  font-size: 0.875em;
  overflow-wrap: anywhere;
}

@media (prefers-reduced-motion: no-preference) {
  .omni-spinner,
  .omni-button[aria-busy="true"]::before {
    animation: omni-spin 0.8s linear infinite;
  }

  .omni-button,
  .omni-row,
  .omni-input,
  .omni-textarea {
    transition: background-color 0.15s ease, border-color 0.15s ease;
  }
}

@keyframes omni-spin {
  to {
    transform: rotate(360deg);
  }
}
`;

/** A token of the kit, named as a page reads it (`var(--omni-text)`). */
export type SpaceThemeTokenSourceName = keyof typeof SPACE_THEME_TOKEN_SOURCES;

/** Each token's value comes from the app's CSS variable of this name. */
export const SPACE_THEME_TOKEN_SOURCES = {
  "--omni-bg": "--background",
  "--omni-surface": "--card-solid",
  "--omni-surface-inset": "--secondary",
  "--omni-hover": "--accent",
  "--omni-text": "--foreground",
  "--omni-text-muted": "--muted-foreground",
  "--omni-link": "--link",
  "--omni-border": "--border",
  // A control's edge needs 3:1 against the page, which the app's border tokens do not reach.
  "--omni-input-border": "--muted-foreground",
  "--omni-action": "--primary-cta",
  "--omni-on-action": "--primary-cta-foreground",
  "--omni-accent": "--primary",
  "--omni-ring": "--ring",
  "--omni-danger": "--destructive",
  // Text on a filled danger control: the page background contrasts with it in both schemes.
  "--omni-on-danger": "--background",
  "--omni-success": "--success",
  "--omni-warning": "--warning",
  "--omni-info": "--info",
  "--omni-radius": "--radius",
} as const;

/** Tokens the host derives from the document rather than one app variable. */
export const SPACE_THEME_DERIVED_TOKEN_NAMES = [
  "--omni-font",
  "--omni-ui-font-size",
  "--omni-scheme",
] as const;

/** Every token the host sends. The frame applies only these names. */
export const SPACE_THEME_TOKEN_NAMES: readonly string[] = [
  ...Object.keys(SPACE_THEME_TOKEN_SOURCES),
  ...SPACE_THEME_DERIVED_TOKEN_NAMES,
];

/**
 * Text and surface pairs the kit's components draw, with the least WCAG contrast each must reach
 * in both schemes. Status colours are not text colours here: a badge's label is the text, and its
 * dot only repeats it.
 */
export const SPACE_KIT_CONTRAST_PAIRS: readonly {
  text: SpaceThemeTokenSourceName;
  background: SpaceThemeTokenSourceName;
  minimum: 3 | 4.5;
}[] = [
  { text: "--omni-text", background: "--omni-bg", minimum: 4.5 },
  { text: "--omni-text", background: "--omni-surface", minimum: 4.5 },
  { text: "--omni-text", background: "--omni-surface-inset", minimum: 4.5 },
  { text: "--omni-text", background: "--omni-hover", minimum: 4.5 },
  { text: "--omni-text-muted", background: "--omni-bg", minimum: 4.5 },
  { text: "--omni-text-muted", background: "--omni-surface", minimum: 4.5 },
  { text: "--omni-link", background: "--omni-bg", minimum: 4.5 },
  { text: "--omni-link", background: "--omni-surface", minimum: 4.5 },
  { text: "--omni-danger", background: "--omni-bg", minimum: 4.5 },
  { text: "--omni-danger", background: "--omni-surface", minimum: 4.5 },
  { text: "--omni-on-action", background: "--omni-action", minimum: 4.5 },
  { text: "--omni-on-danger", background: "--omni-danger", minimum: 4.5 },
  { text: "--omni-input-border", background: "--omni-bg", minimum: 3 },
  { text: "--omni-action", background: "--omni-bg", minimum: 3 },
  { text: "--omni-ring", background: "--omni-bg", minimum: 3 },
  { text: "--omni-ring", background: "--omni-surface", minimum: 3 },
];

/**
 * The app's theme as the host reads it. `root` holds the tokens' values (the innermost theme root),
 * `dark` is the app's scheme, and `text` is the element the app's text inherits its size and font from.
 * `computed` is `getComputedStyle`.
 */
export interface SpaceThemeSource {
  root: unknown;
  dark: boolean;
  text: unknown;
  computed: (element: unknown) => {
    getPropertyValue: (name: string) => string;
    fontSize: string;
    fontFamily: string;
  };
}

/**
 * Reads the app's current theme. A token whose app variable is empty is left out, so the frame
 * keeps its fallback for it.
 */
export function readSpaceTheme(source: SpaceThemeSource): SpaceTheme {
  const rootStyle = source.computed(source.root);
  const textStyle = source.computed(source.text);
  const tokens: Record<string, string> = {};
  for (const [token, appVariable] of Object.entries(SPACE_THEME_TOKEN_SOURCES)) {
    const value = rootStyle.getPropertyValue(appVariable).trim();
    if (value !== "") tokens[token] = value;
  }
  tokens["--omni-font"] = textStyle.fontFamily.trim();
  tokens["--omni-ui-font-size"] = textStyle.fontSize.trim();
  return { colorScheme: source.dark ? "dark" : "light", tokens };
}
