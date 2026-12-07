import {
  bundledLanguages,
  bundledLanguagesInfo,
  createHighlighter,
  type BundledLanguage,
  type BundledTheme,
  type HighlighterGeneric,
  type TokensResult,
} from "shiki";
import type { CodeHighlighterPlugin, ThemeInput } from "streamdown";

// Chat code highlighting on Shiki's default Oniguruma (WASM) engine, which bounds each
// match. @streamdown/code's JavaScript RegExp engine can backtrack for minutes on some
// grammar rules (such as Go's one-line struct pattern), freezing the tab.

const DEFAULT_THEMES: [ThemeInput, ThemeInput] = ["github-light", "github-dark"];

const languageIdsByAlias = new Map(
  bundledLanguagesInfo.flatMap((info) => (info.aliases ?? []).map((alias) => [alias, info.id])),
);

const resolveLanguage = (language: string): string => {
  const normalized = language.trim().toLowerCase();
  return languageIdsByAlias.get(normalized) ?? normalized;
};

const isBundledLanguage = (language: string): language is BundledLanguage =>
  Object.hasOwn(bundledLanguages, language);

const themeName = (theme: ThemeInput): string =>
  typeof theme === "string" ? theme : (theme.name ?? "custom");

const highlighters = new Map<string, Promise<HighlighterGeneric<BundledLanguage, BundledTheme>>>();
const tokensCache = new Map<string, TokensResult>();
const subscribers = new Map<string, Set<(result: TokensResult) => void>>();

const getHighlighter = (language: BundledLanguage | "text", themes: [ThemeInput, ThemeInput]) => {
  const key = `${language}\0${themeName(themes[0])}\0${themeName(themes[1])}`;
  let highlighter = highlighters.get(key);
  if (!highlighter) {
    highlighter = createHighlighter({ themes, langs: [language] });
    highlighters.set(key, highlighter);
    // A failed grammar or theme load is retried on the next highlight.
    // oxlint-disable-next-line eslint-plugin-promise(prefer-await-to-then)
    void highlighter.catch(() => highlighters.delete(key));
  }
  return highlighter;
};

export const shikiCodePlugin: CodeHighlighterPlugin = {
  name: "shiki",
  type: "code-highlighter",
  getThemes: () => DEFAULT_THEMES,
  getSupportedLanguages: () => Object.keys(bundledLanguages) as BundledLanguage[],
  supportsLanguage: (language) => isBundledLanguage(resolveLanguage(language)),
  highlight: ({ code, language, themes }, callback) => {
    const resolved = resolveLanguage(language);
    const lang = isBundledLanguage(resolved) ? resolved : "text";
    const light = themeName(themes[0]);
    const dark = themeName(themes[1]);
    const cacheKey = `${lang}\0${light}\0${dark}\0${code}`;
    const cached = tokensCache.get(cacheKey);
    if (cached) return cached;

    const pending = subscribers.get(cacheKey);
    if (pending) {
      if (callback) pending.add(callback);
      return null;
    }
    subscribers.set(cacheKey, new Set(callback ? [callback] : []));

    getHighlighter(lang, themes)
      // oxlint-disable-next-line eslint-plugin-promise(prefer-await-to-then)
      .then((highlighter) => {
        const result = highlighter.codeToTokens(code, { lang, themes: { light, dark } });
        tokensCache.set(cacheKey, result);
        for (const notify of subscribers.get(cacheKey) ?? []) notify(result);
        subscribers.delete(cacheKey);
      })
      // oxlint-disable-next-line eslint-plugin-promise(prefer-await-to-then), eslint-plugin-promise(prefer-await-to-callbacks)
      .catch((error: unknown) => {
        console.error("Failed to highlight code:", error);
        subscribers.delete(cacheKey);
      });
    return null;
  },
};
