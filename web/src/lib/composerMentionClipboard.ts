import {
  SESSION_MENTION_HINT,
  composerInlineMentions,
  fileMentionToken,
  findMentionTokens,
  isAbsolutePath,
  mentionItemPath,
  mentionMarkerFor,
  mergeTaggedDrafts,
  recallFileMentions,
  recallSessionMentions,
  sessionMentionMarker,
  sessionMentionToken,
  type LiveMentions,
  type TaggedMentions,
} from "@/lib/composerMentions";
import { rememberCopiedSessionMarkers } from "@/lib/copiedSessionMarkers";

const MARKER_ATTRIBUTE = "data-omnigent-mention";
const TOKEN_ATTRIBUTE = "data-omnigent-token";
const BLOCK_ELEMENT =
  /^(?:ADDRESS|ARTICLE|ASIDE|BLOCKQUOTE|BR|CAPTION|CENTER|DD|DETAILS|DIALOG|DIV|DL|DT|FIELDSET|FIGCAPTION|FIGURE|FOOTER|FORM|H[1-6]|HEADER|HGROUP|HR|LI|MAIN|MENU|NAV|OL|P|PRE|SECTION|SUMMARY|TABLE|TBODY|TD|TFOOT|TH|THEAD|TR|UL)$/;

function isInlineSibling(node: Node | null): boolean {
  return (
    !!node &&
    (node.nodeType === Node.TEXT_NODE ||
      (node.nodeType === Node.ELEMENT_NODE && !BLOCK_ELEMENT.test(node.nodeName)))
  );
}

/** A selection entirely inside a pill omits the wrapper from the browser's HTML. */
export function copySelectedTranscriptChip(
  event: Pick<
    ClipboardEvent,
    "clipboardData" | "currentTarget" | "defaultPrevented" | "preventDefault"
  >,
): void {
  const selection = document.getSelection();
  const container = event.currentTarget;
  if (
    !selection ||
    selection.isCollapsed ||
    !selection.rangeCount ||
    !(container instanceof Element)
  )
    return;
  // shortcut: selections starting outside a user bubble are not recorded; broaden capture to support them.
  const copied = Array.from(container.querySelectorAll(`[${MARKER_ATTRIBUTE}]`))
    .filter((chip) => selection.containsNode(chip, true))
    .map((chip) => chip.getAttribute(MARKER_ATTRIBUTE)!)
    .filter((marker) => marker.startsWith("[Session: "));
  rememberCopiedSessionMarkers(copied);
  if (event.defaultPrevented || !event.clipboardData || selection.rangeCount !== 1) return;
  const node = selection.getRangeAt(0).commonAncestorContainer;
  const element = node instanceof Element ? node : node.parentElement;
  const chip = element?.closest(`[${MARKER_ATTRIBUTE}][${TOKEN_ATTRIBUTE}]`);
  const token = chip?.getAttribute(TOKEN_ATTRIBUTE);
  if (
    !(event.currentTarget instanceof Node) ||
    !chip ||
    !event.currentTarget.contains(chip) ||
    !token ||
    selection.toString() !== token
  )
    return;
  event.clipboardData.setData("text/plain", token);
  event.clipboardData.setData("text/html", chip.outerHTML);
  event.preventDefault();
}

/** Copy only whole file and session tokens, scanning attachment tokens too. */
export function copyMentionSelection(
  clipboard: DataTransfer,
  text: string,
  from: number,
  to: number,
  mentions: LiveMentions,
): boolean {
  const tags = composerInlineMentions({ files: mentions.files, sessions: mentions.sessions }, null);
  const markers = new Map(tags.map(({ token, marker }) => [token, marker]));
  const sessions = new Set(
    composerInlineMentions({ files: [], sessions: mentions.sessions }, null).map(
      ({ token }) => token,
    ),
  );
  const namespace = composerInlineMentions(mentions, null).map(({ token }) => token);
  const ranges = findMentionTokens(text, namespace).filter(
    (range) => range.start >= from && range.end <= to && markers.has(range.token),
  );
  if (!ranges.length) return false;
  const container = document.createElement("div");
  let cursor = from;
  const copiedSessions: string[] = [];
  for (const range of ranges) {
    container.append(document.createTextNode(text.slice(cursor, range.start)));
    const chip = document.createElement("span");
    chip.setAttribute(MARKER_ATTRIBUTE, markers.get(range.token)!);
    chip.setAttribute(TOKEN_ATTRIBUTE, range.token);
    if (sessions.has(range.token)) copiedSessions.push(markers.get(range.token)!);
    chip.textContent = range.token;
    container.append(chip);
    cursor = range.end;
  }
  container.append(document.createTextNode(text.slice(cursor, to)));
  clipboard.setData("text/plain", text.slice(from, to));
  clipboard.setData("text/html", container.innerHTML);
  rememberCopiedSessionMarkers(copiedSessions);
  return true;
}

/** A recovered chip's canonical token and its original visible label in the plain text. */
export interface ClipboardMentionRange {
  start: number;
  end: number;
  token: string;
  original: string;
}

export interface MentionClipboardDraft {
  text: string;
  mentions: TaggedMentions;
  ranges: ClipboardMentionRange[];
}

/** Read untrusted clipboard HTML without mounting it and recover complete valid markers. */
export function readMentionClipboard(
  clipboardText: string,
  html: string,
  copiedMarkers: ReadonlySet<string>,
): MentionClipboardDraft | null {
  if (!clipboardText || !html.includes(MARKER_ATTRIBUTE)) return null;
  const plain = clipboardText.replace(/\r\n?/g, "\n");
  const template = document.createElement("template");
  template.innerHTML = html;
  const chips = template.content.querySelectorAll(`[${MARKER_ATTRIBUTE}][${TOKEN_ATTRIBUTE}]`);
  if (!chips.length) return null;
  const positions: number[] = [];
  let characters = "";
  for (let index = 0; index < plain.length; index++) {
    if (!/\s/.test(plain[index]!)) {
      positions.push(index);
      characters += plain[index];
    }
  }
  if ((template.content.textContent ?? "").replace(/\s/g, "") !== characters) return null;

  const offsets = new Map<Element, number>();
  const walker = document.createTreeWalker(
    template.content,
    NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT,
  );
  let count = 0;
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (node instanceof Element && node.hasAttribute(MARKER_ATTRIBUTE)) offsets.set(node, count);
    if (node.nodeType === Node.TEXT_NODE)
      count += (node.textContent ?? "").replace(/\s/g, "").length;
  }
  let text = "";
  let cursor = 0;
  let mentions: TaggedMentions | undefined;
  const ranges: ClipboardMentionRange[] = [];
  for (const chip of chips) {
    const selected = chip.getAttribute(TOKEN_ATTRIBUTE)!;
    const marker = chip.getAttribute(MARKER_ATTRIBUTE)!;
    if (!selected.startsWith("@") || chip.textContent !== selected) continue;
    const offset = offsets.get(chip)!;
    const length = selected.replace(/\s/g, "").length;
    const start = positions[offset];
    const end = positions[offset + length - 1];
    if (
      start === undefined ||
      end === undefined ||
      start < cursor ||
      plain.slice(start, end + 1) !== selected
    )
      continue;

    const sessions = recallSessionMentions(`${marker}\n\n${SESSION_MENTION_HINT}`).sessions;
    const files = sessions.length ? [] : recallFileMentions(marker).files;
    if (sessions.length + files.length !== 1) continue;
    let token: string;
    if (sessions.length) {
      if (!copiedMarkers.has(marker)) continue;
      const session = sessions[0]!;
      if (sessionMentionMarker(session) !== marker) continue;
      token = sessionMentionToken(session, []);
    } else {
      const file = files[0]!;
      const path = mentionItemPath(file);
      if (
        !file.path ||
        isAbsolutePath(path) ||
        /^[A-Za-z]:/.test(path) ||
        path.startsWith("\\") ||
        path.startsWith("~") ||
        file.path.split(/[\\/]/).includes("..")
      )
        continue;
      if (
        marker !== mentionMarkerFor(null, path) &&
        marker !== mentionMarkerFor("codex-native", path)
      )
        continue;
      token = fileMentionToken(file);
    }
    const merged = mergeTaggedDrafts(mentions, { text: token, mentions: { files, sessions } });
    const previous = chip.previousSibling;
    const next = chip.nextSibling;
    const dropBefore =
      start > cursor &&
      plain[start - 1] === "\n" &&
      isInlineSibling(previous) &&
      !(previous?.textContent ?? "").endsWith("\n");
    const dropAfter =
      plain[end + 1] === "\n" &&
      isInlineSibling(next) &&
      !(next?.textContent ?? "").startsWith("\n");
    text += plain.slice(cursor, dropBefore ? start - 1 : start);
    ranges.push({
      start: text.length,
      end: text.length + merged.text.length,
      token: merged.text,
      original: selected,
    });
    text += merged.text;
    cursor = end + 1 + (dropAfter ? 1 : 0);
    mentions = merged.mentions;
  }
  return mentions ? { text: text + plain.slice(cursor), mentions, ranges } : null;
}
