import {
  SESSION_MENTION_HINT,
  composerInlineMentions,
  findMentionTokens,
  mentionItemPath,
  mentionMarkerFor,
  mergeTaggedDrafts,
  recallFileMentions,
  recallSessionMentions,
  sessionMentionMarker,
  type TaggedMentions,
} from "@/lib/composerMentions";

const MENTION_ATTRIBUTE = "data-omnigent-mention";
const TOKEN_ATTRIBUTE = "data-omnigent-token";

/** A selection wholly inside a pill otherwise copies without its surrounding element. */
export function copySelectedTranscriptChip(event: ClipboardEvent): void {
  const selection = document.getSelection();
  if (event.defaultPrevented || !event.clipboardData || !selection || selection.rangeCount !== 1)
    return;
  const node = selection.getRangeAt(0).commonAncestorContainer;
  const element = node instanceof Element ? node : node.parentElement;
  const chip = element?.closest(`[${MENTION_ATTRIBUTE}][${TOKEN_ATTRIBUTE}]`);
  const token = chip?.getAttribute(TOKEN_ATTRIBUTE);
  if (
    !chip?.closest('[data-testid="user-message-content"]') ||
    !token ||
    selection.toString() !== token
  )
    return;
  event.clipboardData.setData("text/plain", token);
  event.clipboardData.setData("text/html", chip.outerHTML);
  event.preventDefault();
}

/** Copy complete tagged tokens as readable text and HTML carrying their sent markers. */
export function copyMentionSelection(
  clipboard: DataTransfer,
  text: string,
  from: number,
  to: number,
  mentions: TaggedMentions,
): boolean {
  const inline = composerInlineMentions(mentions.files, mentions.sessions, null);
  const markers = new Map(inline.map((mention) => [mention.token, mention.marker]));
  const ranges = findMentionTokens(text, [...markers.keys()]).filter(
    (range) => range.start >= from && range.end <= to,
  );
  if (!ranges.length) return false;
  const container = document.createElement("div");
  let position = from;
  for (const range of ranges) {
    container.append(document.createTextNode(text.slice(position, range.start)));
    const chip = document.createElement("span");
    chip.setAttribute(MENTION_ATTRIBUTE, markers.get(range.token)!);
    chip.setAttribute(TOKEN_ATTRIBUTE, range.token);
    chip.textContent = range.token;
    container.append(chip);
    position = range.end;
  }
  container.append(document.createTextNode(text.slice(position, to)));
  clipboard.setData("text/plain", text.slice(from, to));
  clipboard.setData("text/html", container.innerHTML);
  return true;
}

/** Recover only complete chips whose HTML and plain text agree. */
export function readMentionClipboard(
  plain: string,
  html: string,
): {
  text: string;
  mentions: TaggedMentions;
} | null {
  if (!plain || !html.includes(MENTION_ATTRIBUTE)) return null;
  const template = document.createElement("template");
  template.innerHTML = html;
  const chips = template.content.querySelectorAll(`[${MENTION_ATTRIBUTE}][${TOKEN_ATTRIBUTE}]`);
  if (!chips.length) return null;
  const source = template.content.textContent ?? "";
  const positions: number[] = [];
  let plainCharacters = "";
  for (let index = 0; index < plain.length; index++) {
    if (!/\s/.test(plain[index]!)) {
      positions.push(index);
      plainCharacters += plain[index];
    }
  }
  if (source.replace(/\s/g, "") !== plainCharacters) return null;

  let text = "";
  let cursor = 0;
  let mentions: TaggedMentions | undefined;
  for (const chip of chips) {
    const token = chip.getAttribute(TOKEN_ATTRIBUTE)!;
    const marker = chip.getAttribute(MENTION_ATTRIBUTE)!;
    if (!token.startsWith("@") || chip.textContent !== token) continue;
    const before = document.createRange();
    before.selectNodeContents(template.content);
    before.setEndBefore(chip);
    const startIndex = before.toString().replace(/\s/g, "").length;
    const length = token.replace(/\s/g, "").length;
    const start = positions[startIndex];
    const end = positions[startIndex + length - 1];
    if (
      start === undefined ||
      end === undefined ||
      start < cursor ||
      plain.slice(start, end + 1) !== token
    )
      continue;

    const session = recallSessionMentions(`${marker}\n\n${SESSION_MENTION_HINT}`).sessions;
    const files = session.length ? [] : recallFileMentions(marker).files;
    if (session.length + files.length !== 1) continue;
    if (session.length) {
      if (sessionMentionMarker(session[0]!) !== marker) continue;
      session[0]!.token = token;
    } else {
      const path = mentionItemPath(files[0]!);
      if (
        marker !== mentionMarkerFor(null, path) &&
        marker !== mentionMarkerFor("codex-native", path)
      )
        continue;
      files[0]!.token = token;
    }
    const merged = mergeTaggedDrafts(mentions, {
      text: token,
      mentions: { files, sessions: session },
    });
    text += plain.slice(cursor, start) + merged.text;
    cursor = end + 1;
    mentions = merged.mentions;
  }
  return mentions ? { text: text + plain.slice(cursor), mentions } : null;
}
