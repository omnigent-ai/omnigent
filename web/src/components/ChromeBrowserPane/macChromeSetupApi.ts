/**
 * The Chrome browser tab's ⋯ menu for the desktop's Mac Chrome: the sign-in
 * window, Copy from my Chrome and Reset run in Electron main
 * (`web/electron/src/macChromeSignIns.js`). The deployment's setting, which no
 * session or host owns, gives the sites to copy, the sign-in start page and the
 * pages that mean the profile needs a sign-in.
 */

import { authenticatedFetch } from "@/lib/identity";
import {
  type MacChromeRouteReply,
  type MacChromeViewerBridge,
  macChromeUser,
} from "@/lib/macChrome";
import {
  type ChromeBrowserSetupBackend,
  copyResultFrom,
  setupResultFrom,
  UNREACHABLE,
} from "./chromeBrowserSetupApi";

/** Patterns a page's address is matched against, as the host's `_matches_any`. */
interface PagePatterns {
  patterns: string[];
  /** `regex`: each matches the whole address; `prefix`: plain address prefixes. */
  match: "regex" | "prefix";
}

/** The parts of the server's Chrome profile setup setting the Mac uses. */
export interface DeploymentSignInSetting {
  /** Sites "Copy from my Chrome" lists, before the user adds or removes any. */
  copySignInDomains: string[];
  /** Where the sign-in window opens when no page is chosen; without it, no page needs a sign-in. */
  setupStartUrl: string | null;
  /** Pages meaning the profile needs a sign-in. */
  needsSetup: PagePatterns;
  /** Pages meaning it needs one only until a sign-in has finished once. */
  firstSetup: PagePatterns;
}

const NO_PATTERNS: PagePatterns = { patterns: [], match: "regex" };
const NO_SETTING: DeploymentSignInSetting = {
  copySignInDomains: [],
  setupStartUrl: null,
  needsSetup: NO_PATTERNS,
  firstSetup: NO_PATTERNS,
};

const strings = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];

function pagePatterns(patterns: unknown, match: unknown): PagePatterns {
  return { patterns: strings(patterns), match: match === "prefix" ? "prefix" : "regex" };
}

/**
 * The deployment's sign-in setting. A server without the route, with the Chrome
 * browser off, or without a setting lists no sites; the user can still add some.
 */
export async function deploymentSignInSetting(): Promise<DeploymentSignInSetting> {
  let body: unknown;
  try {
    const response = await authenticatedFetch("/v1/chrome_browser/profile_setup");
    if (!response.ok) return NO_SETTING;
    body = await response.json();
  } catch {
    return NO_SETTING;
  }
  const deployment =
    typeof body === "object" && body !== null
      ? (body as { deployment?: unknown }).deployment
      : null;
  if (typeof deployment !== "object" || deployment === null) return NO_SETTING;
  const fields = deployment as Record<string, unknown>;
  const startUrl = fields.setup_start_url;
  return {
    copySignInDomains: strings(fields.copy_sign_in_domains),
    setupStartUrl: typeof startUrl === "string" && startUrl ? startUrl : null,
    needsSetup: pagePatterns(fields.needs_setup_patterns, fields.needs_setup_match),
    firstSetup: pagePatterns(fields.first_setup_patterns, fields.first_setup_match),
  };
}

const BARE_ORIGIN = /^[a-z][a-z0-9+.-]*:\/\/[^/?#]+$/i;

/** The host's `address_prefix_matches`: a bare origin must end at the host. */
function prefixMatches(prefix: string, url: string): boolean {
  const trimmed = prefix.trim();
  if (!trimmed || !url.startsWith(trimmed)) return false;
  const rest = url.slice(trimmed.length);
  return rest === "" || !BARE_ORIGIN.test(trimmed) || "/?#".includes(rest[0]);
}

// Longer addresses and patterns aren't matched: a page controls its address, and the UI thread
// must never spend long on one.
const MAX_MATCHED_URL = 2048;
const MAX_PATTERN = 512;
// A literal address, optionally followed by `.*`: compared as text, with no regex at all.
const LITERAL_PATTERN = /^((?:\\[^a-zA-Z0-9]|[^\\.*+?()[\]{}|^$])*)(\.\*)?$/;
const QUANTIFIER = /^(?:[*+?]|\{(\d{1,3})(?:(,)(\d{0,3}))?\})/;
// Escapes standing for a character set, and for the string's ends.
const CLASS_ESCAPES = new Set(["d", "D", "w", "W", "s", "S"]);
const ANCHOR_ESCAPES = new Set(["A", "Z"]);

type CompiledPattern = (url: string) => boolean;
const compiled = new Map<string, CompiledPattern | null>();
let warnedUnusable = false;

/** The alternatives of a group of plain text, `(signin|remediate)`; null for anything more. */
function plainAlternatives(body: string): string[] | null {
  const alternatives = [""];
  for (let at = 0; at < body.length; at += 1) {
    const char = body[at];
    if (char === "|") alternatives.push("");
    else if (char === "\\") {
      const next = body[at + 1];
      if (next === undefined || /[a-zA-Z0-9]/.test(next)) return null;
      alternatives[alternatives.length - 1] += next;
      at += 1;
    } else if (".*+?()[]{}^$".includes(char)) return null;
    else alternatives[alternatives.length - 1] += char;
  }
  return alternatives;
}

/**
 * Whether a server pattern is in the grammar this pane runs, whose every match takes time about
 * the address's length times the pattern's: text, escapes, `.` and character classes; repeats of
 * one of those only, at most one that can vary besides a trailing `.*`; and unrepeated groups of
 * plain-text alternatives none of which begins another, so at most one fits at any place.
 * Lookarounds, back-references and repeated groups, the shapes that backtrack, aren't in it, nor
 * is Python-only syntax.
 */
function inSafeGrammar(source: string, ignoreCase: boolean): boolean {
  let varying = 0;
  let atom = false;
  for (let at = 0; at < source.length;) {
    const rest = source.slice(at);
    const quantifier = QUANTIFIER.exec(rest);
    if (quantifier) {
      if (!atom) return false;
      atom = false;
      let length = quantifier[0].length;
      // A lazy repeat matches the same strings; a possessive one isn't JavaScript.
      if (source[at + length] === "?") length += 1;
      else if (source[at + length] === "+") return false;
      const fixed = quantifier[1] !== undefined && quantifier[2] === undefined;
      const trailingAny =
        rest.startsWith("*") &&
        length === 1 &&
        at + 1 === source.length &&
        source[at - 1] === "." &&
        source[at - 2] !== "\\";
      if (!fixed && !trailingAny) varying += 1;
      if (varying > 1) return false;
      at += length;
      continue;
    }
    const char = source[at];
    if (char === "\\") {
      const next = source[at + 1];
      if (next === undefined) return false;
      if (ANCHOR_ESCAPES.has(next)) atom = false;
      else if (CLASS_ESCAPES.has(next) || !/[a-zA-Z0-9]/.test(next)) atom = true;
      else return false;
      at += 2;
    } else if (char === "[") {
      // A class to its closing bracket; a `]` first, or escaped, is part of it.
      let end = at + 1;
      if (source[end] === "^") end += 1;
      if (source[end] === "]") end += 1;
      while (end < source.length && source[end] !== "]") end += source[end] === "\\" ? 2 : 1;
      if (end >= source.length) return false;
      atom = true;
      at = end + 1;
    } else if (char === "(") {
      const close = source.indexOf(")", at);
      if (close === -1) return false;
      // Plain, non-capturing or named; any other `(?` is a lookaround, a flag or a reference.
      const opening = /^\?(?::|P?<[A-Za-z_]\w*>)/.exec(source.slice(at + 1, close));
      const body = source.slice(at + 1 + (opening?.[0].length ?? 0), close);
      if (body.startsWith("?")) return false;
      const alternatives = plainAlternatives(body)?.map((text) =>
        ignoreCase ? text.toLowerCase() : text,
      );
      if (alternatives === undefined) return false;
      // `(a|aa)`, `(x|x)` or `(|x)`: more than one could fit at a place, so a failing match tries each.
      if (alternatives.some((a, i) => alternatives.some((b, j) => i !== j && b.startsWith(a)))) {
        return false;
      }
      // Never repeated: the group is one choice among texts, made once.
      if (QUANTIFIER.test(source.slice(close + 1))) return false;
      atom = false;
      at = close + 1;
    } else if (char === ")" || char === "|" || char === "{" || char === "}") {
      return false;
    } else {
      atom = char !== "^" && char !== "$";
      at += 1;
    }
  }
  return true;
}

/**
 * A server pattern (Python `re`, matched with `fullmatch`) as a check this pane can run safely:
 * text comparison for a literal, a RegExp for one in the safe grammar, or null for any other,
 * which never matches here.
 */
function compilePattern(pattern: string): CompiledPattern | null {
  if (compiled.has(pattern)) return compiled.get(pattern) ?? null;
  let check: CompiledPattern | null = null;
  const literal = pattern.length <= MAX_PATTERN ? LITERAL_PATTERN.exec(pattern) : null;
  if (literal) {
    const text = literal[1].replace(/\\(.)/g, "$1");
    check = literal[2] ? (url) => url.startsWith(text) : (url) => url === text;
  } else if (pattern.length <= MAX_PATTERN) {
    let source = pattern;
    let flags = "";
    // Python's leading inline flags and string anchors, in JS's spelling.
    const inline = /^\(\?([aiLmsux]+)\)/.exec(source);
    if (inline) {
      source = source.slice(inline[0].length);
      if (inline[1].includes("i")) flags += "i";
      if (inline[1].includes("s")) flags += "s";
    }
    if (inSafeGrammar(source, flags.includes("i"))) {
      source = source
        .replace(/\(\?P</g, "(?<")
        .replace(/\\A/g, "^")
        .replace(/\\Z/g, "$");
      try {
        const regex = new RegExp(`^(?:${source})$`, flags);
        check = (url) => regex.test(url);
      } catch {
        check = null;
      }
    }
  }
  if (check === null && !warnedUnusable) {
    warnedUnusable = true;
    console.warn("[mac-chrome] a sign-in pattern can't be matched here and is skipped");
  }
  compiled.set(pattern, check);
  return check;
}

function matchesAny({ patterns, match }: PagePatterns, url: string): boolean {
  if (url.length > MAX_MATCHED_URL) return false;
  return patterns.some((pattern) => {
    if (match === "prefix") return prefixMatches(pattern, url);
    return compilePattern(pattern)?.(url) ?? false;
  });
}

/**
 * Whether a page at `url` means the Mac's Chrome needs a sign-in, as the host's `needs_setup`;
 * `setupCompleted`: a sign-in window has finished on this profile since the app started.
 */
export function macChromeNeedsSetup(
  setting: DeploymentSignInSetting,
  url: string,
  setupCompleted: boolean,
): boolean {
  if (setting.setupStartUrl === null || !url) return false;
  return (
    matchesAny(setting.needsSetup, url) || (!setupCompleted && matchesAny(setting.firstSetup, url))
  );
}

async function asked(call: () => Promise<MacChromeRouteReply>): Promise<MacChromeRouteReply> {
  try {
    const reply = await call();
    return typeof reply === "object" && reply !== null
      ? reply
      : { status: "error", error: "The desktop app didn't answer. Try again." };
  } catch {
    return { status: "error", error: UNREACHABLE };
  }
}

/** The ⋯ menu on this desktop's Mac Chrome; `setting` is read once per call that needs it. */
export function macChromeSetupBackend(
  bridge: MacChromeViewerBridge,
  setting: () => Promise<DeploymentSignInSetting> = deploymentSignInSetting,
): ChromeBrowserSetupBackend {
  const setup = async (call: () => Promise<MacChromeRouteReply>) =>
    setupResultFrom(await asked(call), 200);
  const copyReply = async (call: () => Promise<MacChromeRouteReply>) =>
    copyResultFrom(await asked(call), 200);
  return {
    // The Mac always has both: a window on its own screen, and the user's own Chrome to copy from.
    // An older shell's importer takes chosen sites only, so it isn't offered every site.
    menuOptions: () =>
      Promise.resolve({
        signIn: true,
        copySignIns: true,
        copyAllSites: bridge.copyAllSites === true,
      }),
    getSetup: () => setup(() => bridge.signInStatus(macChromeUser())),
    startSetup: async (_sessionId, startUrl) => {
      const start = startUrl ?? (await setting()).setupStartUrl ?? undefined;
      return setup(() => bridge.signIn(start, macChromeUser()));
    },
    cancelSetup: () => setup(() => bridge.cancelSignIn(macChromeUser())),
    reset: () => setup(() => bridge.resetBrowser(macChromeUser())),
    previewCopy: async () => {
      const { copySignInDomains } = await setting();
      return copyReply(() => bridge.previewCopySignIns(copySignInDomains, macChromeUser()));
    },
    copy: (_sessionId, sites) =>
      copyReply(() =>
        sites === "all"
          ? bridge.copySignIns([], { ...macChromeUser(), all: true })
          : bridge.copySignIns([...sites], macChromeUser()),
      ),
  };
}
