import { mentionMarkerFor, sessionMentionMarker, type SentMention } from "@/lib/composerMentions";

// A markdown link whose title starts with this renders as a mention pill.
const MENTION_TITLE_PREFIX = "omnigent-mention:";

const MARKDOWN_SPECIAL_RE = /[\\`*_[\]<>~|#]/g;

/** A server-resolved person form and the safe name its chip displays. */
export interface PersonMentionForm {
  form: string;
  label: string;
}

/** Inline markdown for a mention; session titles follow the ID after `;`. */
export function mentionPillMarkdown(mention: SentMention): string {
  if (mention.kind === "session") {
    const label = `@${mention.title}`.replace(MARKDOWN_SPECIAL_RE, "\\$&");
    const sub = mention.isSubagent ? "yes" : "no";
    // A fragment href survives link hardening untouched; the id and title ride in the title.
    return `[${label}](#mention "${MENTION_TITLE_PREFIX}session:${sub}:${mention.id};${encodeURIComponent(mention.title)}")`;
  }
  const label = `@${mention.path}`.replace(MARKDOWN_SPECIAL_RE, "\\$&");
  return `[${label}](#mention "${MENTION_TITLE_PREFIX}file:${encodeURIComponent(mention.path)}")`;
}

/** What a mention link's title encodes, or ``null`` for an ordinary link. */
export type MentionPillTarget =
  | {
      kind: "session";
      id: string;
      isSubagent: boolean;
      /** The session's title, which only a hand-written link can lack. */
      title?: string;
    }
  | { kind: "file"; path: string; isDir: boolean; lineSpan?: string };

export function parseMentionPillTitle(title: unknown): MentionPillTarget | null {
  if (typeof title !== "string" || !title.startsWith(MENTION_TITLE_PREFIX)) return null;
  const rest = title.slice(MENTION_TITLE_PREFIX.length);
  const session = /^session:(yes|no):([A-Za-z0-9_:-]+)(?:;(.*))?$/.exec(rest);
  if (session) {
    return {
      kind: "session",
      id: session[2],
      isSubagent: session[1] === "yes",
      ...decodedSessionTitle(session[3]),
    };
  }
  if (!rest.startsWith("file:")) return null;
  let raw: string;
  try {
    raw = decodeURIComponent(rest.slice("file:".length));
  } catch {
    return null;
  }
  // "path:3-9" tags a line span; the opener wants the file itself.
  const span = /:(\d+-\d+)$/.exec(raw);
  const path = span ? raw.slice(0, span.index) : raw;
  return {
    kind: "file",
    path: path.replace(/\/$/, ""),
    isDir: path.endsWith("/"),
    ...(span ? { lineSpan: span[1] } : {}),
  };
}

/** A session pill's title when it decodes; a malformed one is dropped, and the pill stays. */
function decodedSessionTitle(encoded: string | undefined): { title?: string } {
  if (encoded === undefined) return {};
  try {
    return { title: decodeURIComponent(encoded) };
  } catch {
    return {};
  }
}

// Older or malformed session links have no recoverable title, so carry no marker.
export function mentionPillMarker(target: MentionPillTarget): string | undefined {
  if (target.kind === "file") {
    if (target.lineSpan) return mentionMarkerFor(null, `${target.path}:${target.lineSpan}`);
    return mentionMarkerFor(null, `${target.path}${target.isDir ? "/" : ""}`);
  }
  if (target.title === undefined) return undefined;
  return sessionMentionMarker({
    id: target.id,
    title: target.title,
    isSubagent: target.isSubagent,
  });
}
