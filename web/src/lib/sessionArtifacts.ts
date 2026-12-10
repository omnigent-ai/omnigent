// Links and files a session's agent produced, read from the loaded transcript so the
// composer's Session links menu can list them and the user can pin any of them.

import type { AnyBlock } from "@/lib/blocks";
import { getFileEditDiff } from "@/lib/toolEditDiff";
import { stripOmnigentPrefix } from "@/lib/toolTitle";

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
  /** The file name. */
  label: string;
}

export interface SessionArtifacts {
  links: SessionLinkArtifact[];
  files: SessionFileArtifact[];
}

/** How many links and files the menu lists, newest first. */
export const MAX_SESSION_ARTIFACTS = 50;
/** How much of one reply or tool output is scanned; a huge log stops early. */
const MAX_SCANNED_CHARS = 200_000;
const MAX_LABEL_CHARS = 120;

const MARKDOWN_LINK = /\[([^\]\n]{1,200})\]\((https?:\/\/[^\s)]+)\)/gi;
// Up to whitespace, quotes or brackets, and ending before trailing punctuation.
const BARE_URL = /https?:\/\/[^\s"'<>`()[\]{}|\\^]*[^\s"'<>`()[\]{}|\\^.,:;!?*~]/gi;
// Tools that create or replace a whole file; edit tools only change part of an existing one.
const FILE_WRITING_TOOLS = new Set(["Write", "sys_os_write", "write", "apply_patch"]);
const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "0.0.0.0", "[::1]"]);

/** The URL in a form a browser opens, or null for anything that isn't http(s). */
export function normalizeArtifactUrl(raw: string): URL | null {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  // Servers listening on every interface print 0.0.0.0, which browsers won't open.
  if (url.hostname === "0.0.0.0") url.hostname = "localhost";
  return url;
}

export function isLoopbackUrl(url: URL): boolean {
  return LOOPBACK_HOSTS.has(url.hostname) || url.hostname.endsWith(".localhost");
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

/** Links in one text, each once in order of first mention, named by any markdown text. */
function linksInText(text: string, localOnly: boolean): FoundLink[] {
  const scanned = text.length > MAX_SCANNED_CHARS ? text.slice(0, MAX_SCANNED_CHARS) : text;
  const mentions: { index: number; raw: string; name: string | null }[] = [
    ...Array.from(scanned.matchAll(MARKDOWN_LINK), (match) => ({
      index: match.index,
      raw: match[2],
      name: match[1].trim(),
    })),
    ...Array.from(scanned.matchAll(BARE_URL), (match) => ({
      index: match.index,
      raw: match[0],
      name: null,
    })),
  ].sort((left, right) => left.index - right.index);
  const found = new Map<string, FoundLink>();
  for (const { raw, name } of mentions) {
    const url = normalizeArtifactUrl(raw);
    if (!url) continue;
    const local = isLoopbackUrl(url);
    if (localOnly && !local) continue;
    const named = !!name && name !== raw;
    const known = found.get(url.href);
    if (known && (known.named || !named)) continue;
    found.set(url.href, {
      link: { url: url.href, label: named ? clip(name) : shortUrlLabel(url), local },
      named,
    });
  }
  return [...found.values()];
}

/**
 * The links and files in a transcript, newest first and each listed once. Links come from the
 * agent's replies, plus loopback addresses from tool output, where a dev server prints its URL;
 * other tool output is full of addresses the agent only read. Files are the ones a tool created
 * or wrote in full; edits to existing files belong to the Changes view.
 */
export function collectSessionArtifacts(blocks: readonly AnyBlock[]): SessionArtifacts {
  const links = new Map<string, FoundLink>();
  const files = new Map<string, SessionFileArtifact>();
  const addLinks = (found: FoundLink[]) => {
    for (const candidate of found) {
      const known = links.get(candidate.link.url);
      // A link keeps its newest position; an older mention only lends it a name.
      if (!known) links.set(candidate.link.url, candidate);
      else if (!known.named && candidate.named) known.link.label = candidate.link.label;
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
        if (!FILE_WRITING_TOOLS.has(stripOmnigentPrefix(execution.name))) continue;
        const diff = getFileEditDiff(execution.name, execution.arguments, execution.output);
        for (const file of diff?.files ?? []) {
          if (file.kind !== "add" && file.kind !== "write") continue;
          const path = file.newPath ?? file.path;
          if (path && !files.has(path)) files.set(path, { path, label: basename(path) });
        }
      }
    }
  }
  return {
    links: Array.from(links.values(), ({ link }) => link).slice(0, MAX_SESSION_ARTIFACTS),
    files: [...files.values()].slice(0, MAX_SESSION_ARTIFACTS),
  };
}
