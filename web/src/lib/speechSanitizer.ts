/**
 * Speech-safe text sanitization for Read Aloud (TTS).
 *
 * Strips Markdown code blocks, tables, URLs, and common credential patterns so
 * neither browser speech synthesis nor opt-in cloud TTS speaks secrets or noisy
 * syntax. Never mutates stored message text.
 */

const QUOTE_PREFIX_RE = /^(?: {0,3}>[ \t]?)+/;
const LIST_PREFIX_RE = /^[ \t]*(?:(?:[-+*]|[0-9]{1,9}[.)])[ \t]+)+/;
const CLI_SECRET_RE =
  /(?<![\w-])--[\w-]*(?:password|passwd|token|secret|api[_-]?key|credential)[ \t]+(?:(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)|(?:'[^'\n]*'|"(?:\\.|[^"\\\n])*"|\\[^\n]|[^\s'"`\\])+)/gi;
const FENCE_RE = /^[ \t]*(`{3,}|~{3,})(.*)$/;
const FORMATTED_LABEL_RE = /(\*\*|__)([\w .-]+)([:=]?)\1/g;
const PEM_KEY_BLOCK_RE =
  /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----/gi;
const SECRET_TOKEN_RE =
  /\bsk_[A-Za-z0-9_-]{8,}\b|\bsk-[A-Za-z0-9_-]{10,}\b|\bdapi[A-Za-z0-9]{10,}\b|\bAIza[A-Za-z0-9_-]{20,}\b|\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b|\bAKIA[0-9A-Z]{16}\b|\bxox[baprs]-[A-Za-z0-9-]{10,}\b|\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b|\bBearer\s+\S+/gi;
const OPAQUE_SECRET_RE =
  /(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]{32,}(?![A-Za-z0-9_]))(?=[A-Za-z0-9_]*[a-z])(?=[A-Za-z0-9_]*[A-Z])(?=[A-Za-z0-9_]*[0-9])[A-Za-z0-9_]{32,}(?![A-Za-z0-9_])/g;
const AUTHORIZATION_RE = /\bauthorization\b["']?\s*[:=]\s*(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\r\n]+)/gi;
const NAMED_SECRET_RE =
  /(?<![\w.-])[\w.-]*(?:token|api(?:[_-]|[ \t]+)?key|secret|password|credential)\b["']?\s*[:=]\s*(?:(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)|"[^"\r\n]*"|'[^'\r\n]*'|(?:(?:basic|bearer)\s+)?\S+)/gi;
const MARKDOWN_LINK_RE = /\[([^\]]+)\]\(([a-zA-Z][a-zA-Z0-9+.-]*:\/\/[^)\s]+)\)/g;
const BARE_URL_RE = /\b[a-zA-Z][a-zA-Z0-9+.-]*:\/\/[^\s<>"']+/g;
const INLINE_CODE_RE = /`([^`\n]+)`/g;
const HEADING_RE = /(^|\n)[ \t]*#{1,6}[ \t]+/g;
const BLOCKQUOTE_RE = /(^|\n)[ \t]*>[ \t]?/g;
const BULLET_RE = /(^|\n)[ \t]*[-*+][ \t]+/g;
const TABLE_SEP_RE = /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$/;
const EMPHASIS_RE = /(\*\*|__|\*|~~)/g;

const MAX_SPEECH_CHARS = 4096;
const TRUNCATION_NOTICE = "... reply truncated for read-aloud";

function markdownColumns(prefix: string): number {
  let column = 0;
  for (const character of prefix) column += character === "\t" ? 4 - (column % 4) : 1;
  return column;
}

export function omitMarkdownBlocks(text: string): string {
  const lines = text.split(/\r\n?|\n/);
  const out: string[] = [];
  let i = 0;
  let fence = "";
  let fenceDepth = 0;
  let listIndent = 0;
  while (i < lines.length) {
    const line = lines[i];
    const prefix = line.match(QUOTE_PREFIX_RE)?.[0] ?? "";
    const depth = prefix.split(">").length - 1;
    const content = line.slice(prefix.length);
    if (
      depth < fenceDepth ||
      (fence &&
        depth === fenceDepth &&
        listIndent &&
        content.trim() &&
        markdownColumns(content.match(/^[ \t]+/)?.[0] ?? "") < listIndent)
    )
      fence = "";
    const listPrefix = !fence ? (content.match(LIST_PREFIX_RE)?.[0] ?? "") : "";
    const marker = content.slice(listPrefix.length).match(FENCE_RE);
    if (fence) {
      if (depth === fenceDepth && marker && marker[1].startsWith(fence) && !marker[2].trim())
        fence = "";
      i++;
      continue;
    }
    if (marker) {
      fence = marker[1];
      fenceDepth = depth;
      listIndent = markdownColumns(listPrefix);
      out.push("Code block omitted.");
      i++;
      continue;
    }
    if (/^(?: {4}|\t)/.test(lines[i]) && (i === 0 || !lines[i - 1].trim())) {
      do {
        i++;
      } while (i < lines.length && (/^(?: {4}|\t)/.test(lines[i]) || !lines[i].trim()));
      out.push("Code block omitted.");
      continue;
    }
    if (
      i + 1 < lines.length &&
      lines[i].includes("|") &&
      lines[i + 1].includes("|") &&
      TABLE_SEP_RE.test(lines[i + 1])
    ) {
      i += 2;
      while (i < lines.length && lines[i].includes("|") && lines[i].trim() !== "") {
        i += 1;
      }
      out.push("Table omitted.");
      continue;
    }
    out.push(lines[i]);
    i += 1;
  }
  return out.join("\n");
}

export interface SanitizedSpeech {
  text: string;
  requestText: string;
  truncated: boolean;
}

export function sanitizeTextForSpeech(text: string): SanitizedSpeech {
  let cleaned = omitMarkdownBlocks(text.replace(PEM_KEY_BLOCK_RE, "Redacted private key."))
    .replace(FORMATTED_LABEL_RE, "$2$3")
    .replace(AUTHORIZATION_RE, "redacted secret")
    .replace(CLI_SECRET_RE, "redacted secret")
    .replace(NAMED_SECRET_RE, "redacted secret")
    .replace(MARKDOWN_LINK_RE, "$1")
    .replace(BARE_URL_RE, "link")
    .replace(SECRET_TOKEN_RE, "redacted secret")
    .replace(OPAQUE_SECRET_RE, "redacted secret");
  cleaned = cleaned.replace(INLINE_CODE_RE, (_m, inner: string) =>
    inner.length <= 48 && !inner.includes("/") ? inner : "code snippet",
  );
  cleaned = cleaned
    .replace(HEADING_RE, "$1")
    .replace(BLOCKQUOTE_RE, "$1")
    .replace(BULLET_RE, "$1")
    .replace(EMPHASIS_RE, "");
  cleaned = cleaned
    .replace(/[ \t]{2,}/g, " ")
    .replace(/\n{3,}/g, "\n\n")
    .trim();

  const prefix = Array.from(cleaned.slice(0, (MAX_SPEECH_CHARS + 1) * 2)).slice(
    0,
    MAX_SPEECH_CHARS + 1,
  );
  const truncated = prefix.length > MAX_SPEECH_CHARS;
  if (!truncated) return { text: cleaned, requestText: cleaned, truncated };
  const cut = prefix.slice(0, MAX_SPEECH_CHARS - TRUNCATION_NOTICE.length - 1).join("");
  const lastSpace = cut.lastIndexOf(" ");
  const spoken = lastSpace > 0 ? cut.slice(0, lastSpace) : cut;
  return {
    text: spoken.trimEnd() + " " + TRUNCATION_NOTICE,
    requestText: prefix.join(""),
    truncated,
  };
}
