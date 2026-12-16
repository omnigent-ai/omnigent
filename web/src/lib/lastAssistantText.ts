// Fetch + extract the agent's final message text for a notification preview.
//
// When a turn ends we want the OS notification body to show the first few
// lines the agent actually wrote ("Sure — I've fixed the badge bug and…")
// instead of the generic "Agent finished and is ready for your input." The
// conversations LIST endpoint that drives `useIdleNotifications` carries no
// message text, so on a turn-end transition we make one extra, best-effort
// fetch of the session's most recent items and pull the last assistant
// `output_text` out of them.
//
// Everything here is defensive and non-throwing: a failed fetch, a session
// that ended on a tool call / elicitation (no trailing assistant text), or an
// unexpected wire shape all resolve to `undefined`, and the caller falls back
// to the generic body. This module never takes down the notification path.

import { authenticatedFetch } from "./identity";

/**
 * How many trailing items to scan for the last assistant message. A turn
 * usually ends on the assistant's final message, but it may be followed by a
 * tool/native-tool item or two, so we look a little way back rather than only
 * at the single newest item.
 */
const SCAN_ITEMS = 12;

/** Default cap for the preview body (chars) — enough for ~3 lines of banner. */
const DEFAULT_MAX_CHARS = 160;

/** Default cap on the number of lines surfaced in the preview. */
const DEFAULT_MAX_LINES = 3;

/**
 * Extract the concatenated `output_text` from a single raw session item,
 * or `undefined` when the item isn't an assistant message with text.
 *
 * Pure and shape-tolerant: the items API returns each item as the server's
 * flattened wire dict (`{ type, role, content: [...] }`), so we duck-type
 * rather than depend on a parsed model. Only `output_text` blocks count —
 * an assistant turn that produced just tool calls yields `undefined`.
 *
 * :param item: One raw item from `GET /v1/sessions/{id}/items`.
 * :returns: The assistant text, or `undefined`.
 */
export function extractAssistantText(item: unknown): string | undefined {
  if (item === null || typeof item !== "object") return undefined;
  const record = item as Record<string, unknown>;
  if (record.type !== "message" || record.role !== "assistant") return undefined;
  const content = record.content;
  if (!Array.isArray(content)) return undefined;
  const parts: string[] = [];
  for (const block of content) {
    if (block === null || typeof block !== "object") continue;
    const b = block as Record<string, unknown>;
    if (b.type === "output_text" && typeof b.text === "string") parts.push(b.text);
  }
  const joined = parts.join("").trim();
  return joined.length > 0 ? joined : undefined;
}

/**
 * Extract a failed turn's headline from a raw `error` item — the classified
 * `title` when present, else the raw `message`. Info-level notices yield
 * `undefined`: they don't mean the turn failed.
 *
 * :param item: One raw item from `GET /v1/sessions/{id}/items`.
 * :returns: The error text, or `undefined`.
 */
export function extractErrorText(item: unknown): string | undefined {
  if (item === null || typeof item !== "object") return undefined;
  const record = item as Record<string, unknown>;
  if (record.type !== "error" || record.level === "info") return undefined;
  for (const value of [record.title, record.message]) {
    if (typeof value === "string" && value.trim().length > 0) return value.trim();
  }
  return undefined;
}

/**
 * A session's latest output for the Inbox: the newest assistant text or error
 * headline, whichever comes last, condensed via {@link previewText}, plus a
 * key naming that item so a caller can tell a new reply from the one it
 * already showed even when both land in the same `updated_at` second.
 *
 * :param items: Raw session items, oldest-to-newest.
 * :param maxChars: Preview character budget (default 160).
 * :returns: The preview, its item key (the item id, else the text), and the
 *     untrimmed `fullText` when the preview cut any of it; `undefined` when no
 *     item carries output text.
 */
export function latestOutput(
  items: readonly unknown[],
  maxChars: number = DEFAULT_MAX_CHARS,
): { key: string; preview: string; fullText?: string } | undefined {
  for (let i = items.length - 1; i >= 0; i--) {
    const text = extractAssistantText(items[i]) ?? extractErrorText(items[i]);
    if (text === undefined) continue;
    const id = (items[i] as Record<string, unknown>).id;
    const preview = previewText(text, maxChars);
    // Uncapped, the preview is every non-empty line; anything shorter was cut.
    const truncated = preview !== previewText(text, Infinity, Infinity);
    return {
      key: typeof id === "string" ? id : text,
      preview,
      ...(truncated ? { fullText: text } : {}),
    };
  }
  return undefined;
}

/**
 * Condense raw assistant text into a short notification body: the first few
 * non-empty lines, capped at a character budget with an ellipsis.
 *
 * Markdown is left as-is (notification bodies render plain text, so `**bold**`
 * just shows its asterisks — acceptable for a preview and not worth a parser).
 *
 * :param text: The full assistant message text.
 * :param maxChars: Maximum characters before truncation (default 160).
 * :param maxLines: Maximum non-empty lines to include (default 3).
 * :returns: A trimmed, capped preview string.
 */
export function previewText(
  text: string,
  maxChars: number = DEFAULT_MAX_CHARS,
  maxLines: number = DEFAULT_MAX_LINES,
): string {
  const lines = text
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line.length > 0)
    .slice(0, maxLines);
  let preview = lines.join("\n");
  if (preview.length > maxChars) {
    preview = `${preview.slice(0, maxChars - 1).trimEnd()}…`;
  }
  return preview;
}

/**
 * The first `count` sentences of assistant text as plain prose: code blocks and
 * heading lines are dropped, and list/quote markers and emphasis are stripped.
 *
 * :param text: The full assistant message text.
 * :param count: How many sentences to keep.
 * :returns: The sentences joined by spaces; empty when no prose remains.
 */
export function leadingSentences(text: string, count: number): string {
  const prose = text
    .replace(/```[\s\S]*?(?:```|$)/g, "\n")
    .split("\n")
    .filter((line) => !/^\s*#{1,6}\s/.test(line))
    .map((line) => line.replace(/^\s*(?:>\s?|[-*+]\s+|\d+[.)]\s+)/, "").trim())
    .filter((line) => line.length > 0)
    .join("\n")
    .replace(/\*\*|__|`/g, "");
  const sentences = new Intl.Segmenter(undefined, { granularity: "sentence" }).segment(prose);
  const leading: string[] = [];
  for (const { segment } of sentences) {
    leading.push(segment.trim());
    // Negative counts need every sentence for slice's relative-to-end behavior.
    if (count >= 0 && leading.length >= count) break;
  }
  return leading.slice(0, count).join(" ");
}

/**
 * Best-effort fetch of the agent's final message text for a session, ready to
 * use as a notification body. Returns `undefined` on any failure or when the
 * session has no trailing assistant text (e.g. it ended on a tool call), so
 * the caller can fall back to a generic message.
 *
 * Fetches the newest items (`order=desc`) and returns the FIRST assistant
 * `output_text` found scanning newest-first — i.e. the message that just
 * completed the turn.
 *
 * :param sessionId: Session/conversation id, e.g. ``"conv_abc123"``.
 * :param maxChars: Optional preview character budget (default 160).
 * :returns: A short preview string, or ``undefined``.
 */
export async function fetchLastAssistantText(
  sessionId: string,
  maxChars: number = DEFAULT_MAX_CHARS,
): Promise<string | undefined> {
  const text = await fetchLastAssistantMessage(sessionId);
  return text === undefined ? undefined : previewText(text, maxChars);
}

/**
 * Best-effort fetch of the agent's final message for a session, untrimmed.
 * Same scan and failure handling as {@link fetchLastAssistantText}.
 *
 * :param sessionId: Session/conversation id, e.g. ``"conv_abc123"``.
 * :returns: The full assistant text, or ``undefined``.
 */
export async function fetchLastAssistantMessage(sessionId: string): Promise<string | undefined> {
  const items = await fetchSessionItems(
    sessionId,
    new URLSearchParams({ limit: String(SCAN_ITEMS), order: "desc" }),
  );
  return firstAssistantText(items);
}

/**
 * How many trailing message items the board's response preview scans. The
 * server filters to `message` items, so tool calls and outputs never consume
 * the window and this spans many turns of tool-heavy activity.
 */
const PREVIEW_SCAN_MESSAGES = 50;

/**
 * The session's most recent assistant message, even mid-turn. A running turn
 * keeps showing its previous response on the project board, so the scan must
 * reach past tool activity; unlike {@link fetchLastAssistantMessage} this does
 * not require the reply to be trailing.
 *
 * :param sessionId: Session/conversation id, e.g. ``"conv_abc123"``.
 * :returns: The full assistant text, or ``undefined``.
 */
export async function fetchPreviousAssistantMessage(
  sessionId: string,
): Promise<string | undefined> {
  const items = await fetchSessionItems(
    sessionId,
    new URLSearchParams({ limit: String(PREVIEW_SCAN_MESSAGES), order: "desc", type: "message" }),
  );
  return firstAssistantText(items);
}

/**
 * One bounded page of a session's newest items, or ``[]`` on any failure —
 * same defensive contract as the fetches above.
 */
async function fetchSessionItems(
  sessionId: string,
  params: URLSearchParams,
): Promise<readonly unknown[]> {
  try {
    // Session-scoped, so it carries the session's host key (see `authenticatedFetch`).
    const res = await authenticatedFetch(
      `/v1/sessions/${encodeURIComponent(sessionId)}/items?${params}`,
    );
    if (!res.ok) return [];
    const json = (await res.json()) as { data?: unknown };
    return Array.isArray(json.data) ? json.data : [];
  } catch {
    // Network error, non-JSON body, etc. — the caller falls back.
    return [];
  }
}

/** The newest assistant text in the page, or ``undefined`` when none. */
function firstAssistantText(items: readonly unknown[]): string | undefined {
  for (const item of items) {
    const text = extractAssistantText(item);
    if (text !== undefined) return text;
  }
  return undefined;
}
