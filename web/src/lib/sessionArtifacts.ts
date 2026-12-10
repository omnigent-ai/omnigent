// Links and files a session's agent produced, read from the loaded transcript so the
// composer's Session links menu can list them and the user can pin any of them.

import type { AnyBlock, ToolResultBlock } from "@/lib/blocks";
import { fileWriteEffects } from "@/lib/toolEditDiff";
import { editApplied } from "@/lib/toolResultSummary";
import { editErrorMessage } from "@/lib/toolValue";

/** A web address the agent shared in a reply, or a local server a tool printed. */
export interface SessionLinkArtifact {
  url: string;
  /** The markdown link text when the agent gave one, else a short form of the URL. */
  label: string;
  /** True for loopback addresses such as a dev server on `localhost`. */
  local: boolean;
}

/** A file the agent created or wrote in full. */
export interface SessionFileArtifact {
  path: string;
  /** The file name, or its path when another listed file has the same name. */
  label: string;
}

export interface SessionArtifacts {
  links: SessionLinkArtifact[];
  files: SessionFileArtifact[];
}

/** How many links and files the menu lists, newest first. */
export const MAX_SESSION_ARTIFACTS = 50;
/** How much of each reply or tool output is scanned; a huge log stops early. */
const MAX_SCANNED_CHARS = 200_000;
const MAX_LABEL_CHARS = 120;

// A URL character, or a parenthesized run of them as in `wiki/Foo_(bar)`.
const URL_PART = String.raw`(?:[^\s"'<>\x60()[\]{}|\\^]|\([^\s"'<>\x60()[\]{}|\\^]*\))`;
// The last character of a bare URL: not trailing punctuation or a parenthesis it didn't open.
const URL_END = String.raw`(?:[^\s"'<>\x60()[\]{}|\\^.,:;!?*~]|\([^\s"'<>\x60()[\]{}|\\^]*\))`;
const IPV6_HOST = String.raw`\[[0-9a-f:.]+\]`;
const MARKDOWN_LINK = new RegExp(
  String.raw`\[([^\]\n]{1,200})\]\((https?:\/\/(?:${IPV6_HOST}${URL_PART}*|${URL_PART}+))\)`,
  "gi",
);
const BARE_URL = new RegExp(
  String.raw`https?:\/\/(?:${IPV6_HOST}(?:${URL_PART}*${URL_END})?|${URL_PART}*${URL_END})`,
  "gi",
);
const LOOPBACK_HOSTS = new Set(["localhost", "[::1]"]);

/** The URL in a form a browser opens, or null for anything that isn't http(s) or has credentials. */
export function normalizeArtifactUrl(raw: string): URL | null {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  if (url.username || url.password) return null;
  // Servers listening on every interface print 0.0.0.0 or [::], which browsers won't open.
  if (url.hostname === "0.0.0.0" || url.hostname === "[::]") url.hostname = "localhost";
  return url;
}

export function isLoopbackUrl(url: URL): boolean {
  const host = url.hostname;
  return LOOPBACK_HOSTS.has(host) || host.endsWith(".localhost") || /^127(?:\.\d+){3}$/.test(host);
}

/** `host/path` without the scheme or a lone trailing slash, for a link with no text. */
export function shortUrlLabel(url: URL): string {
  const path = url.pathname === "/" ? "" : url.pathname;
  return clip(`${url.host}${path}${url.search}`);
}

function clip(text: string): string {
  const trimmed = text.trim();
  return trimmed.length > MAX_LABEL_CHARS ? `${trimmed.slice(0, MAX_LABEL_CHARS - 1)}…` : trimmed;
}

function basename(path: string): string {
  return path.replace(/\/+$/, "").split("/").pop() || path;
}

interface FoundLink {
  link: SessionLinkArtifact;
  /** Whether the label is link text the agent wrote rather than the shortened URL. */
  named: boolean;
}

/**
 * Links in one text, each once in order of first mention, named by its latest markdown text.
 * A URL inside a markdown link's text or target counts only as that link.
 */
function linksInText(text: string, localOnly: boolean): FoundLink[] {
  const scanned = text.length > MAX_SCANNED_CHARS ? text.slice(0, MAX_SCANNED_CHARS) : text;
  const markdown = Array.from(scanned.matchAll(MARKDOWN_LINK), (match) => ({
    index: match.index,
    end: match.index + match[0].length,
    raw: match[2],
    name: match[1].trim(),
  }));
  const insideMarkdown = (index: number) =>
    markdown.some((link) => index >= link.index && index < link.end);
  const bare = Array.from(scanned.matchAll(BARE_URL), (match) => ({
    index: match.index,
    raw: match[0],
    name: null,
  })).filter((mention) => !insideMarkdown(mention.index));
  const mentions = [...markdown, ...bare].sort((left, right) => left.index - right.index);
  const found = new Map<string, FoundLink>();
  for (const { raw, name } of mentions) {
    const url = normalizeArtifactUrl(raw);
    if (!url) continue;
    const local = isLoopbackUrl(url);
    if (localOnly && !local) continue;
    const named = !!name && name !== raw;
    const known = found.get(url.href);
    if (known && !named) continue;
    // Setting a known key keeps its first-mention position.
    found.set(url.href, {
      link: { url: url.href, label: named ? clip(name) : shortUrlLabel(url), local },
      named,
    });
  }
  return [...found.values()];
}

/** Whether a tool's output says its write or patch applied. */
function writeSucceeded(name: string, output: string | null): boolean {
  return output !== null && editErrorMessage(output) === null && editApplied(name, output);
}

/**
 * The links and files in a transcript, newest first and each listed once. Links come from the
 * agent's replies, plus loopback addresses from tool output, where a dev server prints its URL;
 * other tool output is full of addresses the agent only read. Files are the ones a tool
 * successfully created or wrote in full and didn't later delete, listed under their latest name;
 * edits to existing files belong to the Changes view. `fileIdentity` maps a path to the file it
 * names, so two spellings of one file are listed once.
 */
export function collectSessionArtifacts(
  blocks: readonly AnyBlock[],
  fileIdentity: (path: string) => string = (path) => path,
): SessionArtifacts {
  const links = new Map<string, FoundLink>();
  const files = new Map<string, string>();
  const removedFiles = new Set<string>();
  // Where a later rename put each path, by identity.
  const renamedTo = new Map<string, string>();
  // Reloaded history keeps a call's result in its own block, matched by response and call id.
  const results = new Map<string, ToolResultBlock>();
  for (const block of blocks) {
    if (block.type === "tool_result") results.set(`${block.ctx.responseId}:${block.callId}`, block);
  }
  const addLinks = (found: FoundLink[]) => {
    for (const candidate of found) {
      const known = links.get(candidate.link.url);
      // A link keeps its newest position and its newest name, which may be an older mention's.
      if (!known) links.set(candidate.link.url, candidate);
      else if (!known.named && candidate.named) links.set(candidate.link.url, candidate);
    }
  };
  for (let index = blocks.length - 1; index >= 0; index--) {
    const block = blocks[index];
    if (block.type === "text_done") {
      addLinks(linksInText(block.fullText, false));
    } else if (block.type === "tool_result") {
      addLinks(linksInText(block.output, true));
    } else if (block.type === "tool_group") {
      for (let position = block.executions.length - 1; position >= 0; position--) {
        const execution = block.executions[position];
        if (execution.output) addLinks(linksInText(execution.output, true));
        const effects = fileWriteEffects(execution.name, execution.arguments);
        const changes = effects.written.length + effects.removed.length + effects.moved.length;
        if (changes === 0) continue;
        const output =
          execution.output ??
          results.get(`${block.ctx.responseId}:${execution.callId}`)?.output ??
          null;
        if (!writeSucceeded(execution.name, output)) continue;
        // Walking newest first, a later delete hides every earlier write of that path, and a
        // later rename lists it under its new name.
        for (const written of effects.written) {
          const identity = fileIdentity(written);
          const path = renamedTo.get(identity) ?? written;
          const current = path === written ? identity : fileIdentity(path);
          if (!removedFiles.has(current) && !files.has(current)) files.set(current, path);
        }
        for (const path of effects.removed) removedFiles.add(fileIdentity(path));
        for (const { from, to } of effects.moved) {
          const destination = fileIdentity(to);
          if (removedFiles.has(destination)) removedFiles.add(fileIdentity(from));
          else renamedTo.set(fileIdentity(from), renamedTo.get(destination) ?? to);
        }
      }
    }
  }
  const listed = [...files.entries()].slice(0, MAX_SESSION_ARTIFACTS);
  const nameCounts = new Map<string, number>();
  for (const [, path] of listed) {
    nameCounts.set(basename(path), (nameCounts.get(basename(path)) ?? 0) + 1);
  }
  return {
    links: Array.from(links.values(), ({ link }) => link).slice(0, MAX_SESSION_ARTIFACTS),
    files: listed.map(([identity, path]) => ({
      path,
      label: (nameCounts.get(basename(path)) ?? 0) > 1 ? clip(identity) : basename(path),
    })),
  };
}
