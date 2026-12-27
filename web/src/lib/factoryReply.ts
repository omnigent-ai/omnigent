// The Factory blocks (`factoryFences.ts`) in a chat's newest assistant reply, for surfaces
// beside the transcript, such as the composer's question tray and the cards pinned at its end.
import remarkGfm from "remark-gfm";
import remarkParse from "remark-parse";
import { unified } from "unified";
import { isUnclosedFence, remarkFindUnclosedFences } from "@/components/charts/unclosedFences";
import {
  type AnyBlock,
  isTerminalCommandInput,
  LIVE_ITEM_PREFIX,
  type TextDone,
} from "@/lib/blocks";
import { type FactoryFence, parseFactoryFence, type QuestionFence } from "@/lib/factoryFences";

/** The parts of a parsed tree this reads. */
interface MarkdownNode {
  type: string;
  lang?: string | null;
  value?: string;
  data?: Record<string, unknown>;
  children?: MarkdownNode[];
}

/** A Factory block in a reply, with the text item it renders in. */
export interface ReplyItemFence {
  itemId: string;
  fence: FactoryFence;
}

/** A reply's Factory blocks in order, and the one it ends on, if any. */
interface ReplyFactoryFences {
  fences: FactoryFence[];
  /** The block that closes the reply's last text, when nothing ran after that text. */
  trailing: FactoryFence | null;
}

// The transcript's parser and closed-fence rule, so a block counts here only when it draws as
// a card there, with quotes, lists and raw HTML read as CommonMark reads them.
const parser = unified().use(remarkParse).use(remarkGfm).use([remarkFindUnclosedFences]);
// Every Factory block's info string has this; text without it skips the parse.
const FACTORY_FENCE_MARK = /factory-/i;

// Turn markers, which show nothing the agent did after its text.
const TURN_MARKERS = new Set<AnyBlock["type"]>(["response_start", "response_end"]);
// A notice that the owner's message didn't send leaves the reply unanswered.
const isPastReplyEnd = (block: AnyBlock) =>
  TURN_MARKERS.has(block.type) || (block.type === "error" && block.unansweredSend !== undefined);

const NO_FENCES: ReplyFactoryFences = { fences: [], trailing: null };
// Each block's parse, so a reply with many texts parses each once.
const parsedBlocks = new WeakMap<TextDone, ReplyFactoryFences>();
// Parsed texts by content, so a re-created block reuses its parse. Only text that mentions a
// Factory block's info string is kept, so a few entries cover every open chat's newest reply.
const parsedTexts = new Map<string, ReplyFactoryFences>();
const PARSED_TEXTS_MAX = 16;

/** The Factory block a node draws as, when it's a closed fenced code block. */
function closedFence(node: MarkdownNode): FactoryFence | null {
  if (node.type !== "code" || isUnclosedFence(node)) return null;
  return parseFactoryFence((node.lang ?? "").toLowerCase(), node.value ?? "");
}

/** The node a parsed text ends on, at any depth: the last child's last child, and so on. */
function lastNode(node: MarkdownNode): MarkdownNode {
  const last = node.children?.at(-1);
  return last === undefined ? node : lastNode(last);
}

function textFences(block: TextDone): ReplyFactoryFences {
  let parsed = parsedBlocks.get(block);
  if (parsed === undefined) {
    parsed = FACTORY_FENCE_MARK.test(block.fullText) ? parseText(block.fullText) : NO_FENCES;
    parsedBlocks.set(block, parsed);
  }
  return parsed;
}

function parseText(text: string): ReplyFactoryFences {
  const cached = parsedTexts.get(text);
  if (cached) return cached;
  const parsed: ReplyFactoryFences = { fences: [], trailing: null };
  const tree = parser.parse(text) as MarkdownNode;
  const visit = (node: MarkdownNode) => {
    const fence = closedFence(node);
    if (fence !== null) parsed.fences.push(fence);
    for (const child of node.children ?? []) visit(child);
  };
  visit(tree);
  parsed.trailing = closedFence(lastNode(tree));
  if (parsedTexts.size >= PARSED_TEXTS_MAX) parsedTexts.delete(parsedTexts.keys().next().value!);
  parsedTexts.set(text, parsed);
  return parsed;
}

/** The blocks after the chat's last user turn: a message, or a shell command shown as one. */
function newestReply(blocks: readonly AnyBlock[]): readonly AnyBlock[] {
  const start = blocks.findLastIndex(
    (block) => block.type === "user_message" || isTerminalCommandInput(block),
  );
  return blocks.slice(start + 1);
}

/**
 * The last block that isn't a turn marker, when it's finished text, or `null`. A native
 * harness's live preview isn't finished until its message posts and replaces it.
 */
function endingText(blocks: readonly AnyBlock[]): TextDone | null {
  for (let index = blocks.length - 1; index >= 0; index--) {
    const block = blocks[index]!;
    if (isPastReplyEnd(block)) continue;
    const finished =
      block.type === "text_done" &&
      block.interrupted !== true &&
      block.previewInterrupted !== true &&
      block.ctx.itemId?.startsWith(LIVE_ITEM_PREFIX) !== true;
    return finished ? block : null;
  }
  return null;
}

/**
 * The Factory blocks in the newest reply, in order, each with the text item it renders in. Text
 * without an item id has no card to stand in for, so it's left out.
 */
export function newestReplyItemFences(blocks: readonly AnyBlock[]): ReplyItemFence[] {
  return newestReply(blocks).flatMap((block) => {
    if (block.type !== "text_done" || block.ctx.itemId === null) return [];
    const { itemId } = block.ctx;
    return textFences(block).fences.map((fence) => ({ itemId, fence }));
  });
}

/**
 * The question the newest reply ends on, while it waits on an answer: `null` once the owner
 * has sent one, even before it posts, or once a newer reply ends any other way.
 */
export function openFactoryQuestion(
  blocks: readonly AnyBlock[],
  pendingUserMessageCount: number,
): QuestionFence | null {
  if (pendingUserMessageCount > 0) return null;
  const ending = endingText(blocks);
  const trailing = ending === null ? null : textFences(ending).trailing;
  return trailing?.kind === "question" ? trailing : null;
}

/** The finished reply the open question (`openFactoryQuestion`) ends, or `null` when none is open. */
export function openFactoryQuestionReply(
  blocks: readonly AnyBlock[],
  pendingUserMessageCount: number,
): { itemId: string | null; text: string; repeatsQuestion: boolean } | null {
  const open = openFactoryQuestion(blocks, pendingUserMessageCount);
  const ending = endingText(blocks);
  if (open === null || ending === null) return null;
  const copies = textFences(ending).fences.filter(
    (fence) =>
      fence.kind === "question" &&
      fence.question === open.question &&
      fence.suggestion === open.suggestion,
  );
  return { itemId: ending.ctx.itemId, text: ending.fullText, repeatsQuestion: copies.length > 1 };
}
