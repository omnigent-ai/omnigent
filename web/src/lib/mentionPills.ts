import type { SentMention } from "@/lib/composerMentions";

// A markdown link whose title starts with this renders as a mention pill.
const MENTION_TITLE_PREFIX = "omnigent-mention:";

const MARKDOWN_SPECIAL_RE = /[\\`*_[\]<>~|#]/g;

/** Inline markdown for a sent mention, rendered as a pill by ``MentionPill``. */
export function mentionPillMarkdown(mention: SentMention): string {
  if (mention.kind === "session") {
    const label = `@${mention.title}`.replace(MARKDOWN_SPECIAL_RE, "\\$&");
    const sub = mention.isSubagent ? "yes" : "no";
    // A fragment href survives link hardening untouched; the id rides in the title.
    let title = "";
    try {
      title = `:title=${encodeURIComponent(mention.title)}`;
    } catch {
      // Keep the target if the title contains an unpaired surrogate.
    }
    return `[${label}](#mention "${MENTION_TITLE_PREFIX}session:${sub}:${mention.id}${title}")`;
  }
  const label = `@${mention.path}`.replace(MARKDOWN_SPECIAL_RE, "\\$&");
  const marker = mention.marker ? `:marker=${encodeURIComponent(mention.marker)}` : "";
  return `[${label}](#mention "${MENTION_TITLE_PREFIX}file:${encodeURIComponent(mention.path)}${marker}")`;
}

/** What a mention link's title encodes, or ``null`` for an ordinary link. */
export type MentionPillTarget =
  | { kind: "session"; id: string; isSubagent: boolean; title?: string }
  | { kind: "file"; path: string; isDir: boolean; lineSpan?: string; marker?: string };

export function parseMentionPillTitle(title: unknown): MentionPillTarget | null {
  if (typeof title !== "string" || !title.startsWith(MENTION_TITLE_PREFIX)) return null;
  const rest = title.slice(MENTION_TITLE_PREFIX.length);
  const session = /^session:(yes|no):([A-Za-z0-9_:-]+?)(?::title=(.*))?$/.exec(rest);
  if (session) {
    const target: MentionPillTarget = {
      kind: "session",
      id: session[2],
      isSubagent: session[1] === "yes",
    };
    if (session[3] !== undefined) {
      try {
        target.title = decodeURIComponent(session[3]);
      } catch {
        // A malformed title does not prevent opening the session.
      }
    }
    return target;
  }
  if (!rest.startsWith("file:")) return null;
  let raw: string;
  const [encodedPath, encodedMarker] = rest.slice("file:".length).split(":marker=");
  try {
    raw = decodeURIComponent(encodedPath!);
  } catch {
    return null;
  }
  // "path:3-9" tags a line span; the opener wants the file itself.
  const span = /:(\d+-\d+)$/.exec(raw);
  const path = span ? raw.slice(0, span.index) : raw;
  const target: MentionPillTarget = {
    kind: "file",
    path: path.replace(/\/$/, ""),
    isDir: path.endsWith("/"),
    ...(span ? { lineSpan: span[1] } : {}),
  };
  if (encodedMarker !== undefined) {
    try {
      target.marker = decodeURIComponent(encodedMarker);
    } catch {
      /* A malformed marker should not hide the file link. */
    }
  }
  return target;
}
