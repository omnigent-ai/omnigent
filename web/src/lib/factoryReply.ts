// The Factory blocks (`factoryFences.ts`) in a chat's newest assistant reply, for surfaces
// beside the transcript, such as the composer's question tray.
import { type AnyBlock, LIVE_ITEM_PREFIX, type TextDone } from "@/lib/blocks";
import { type FactoryFence, parseFactoryFence, type QuestionFence } from "@/lib/factoryFences";
import { scanCodeFences } from "@/lib/markdownFences";

/** A reply's Factory blocks in order, and the one it ends on, if any. */
export interface ReplyFactoryFences {
  fences: FactoryFence[];
  /** The block that closes the reply's last text, when nothing ran after that text. */
  trailing: FactoryFence | null;
}

// Turn markers, which show nothing the agent did after its text.
const TURN_MARKERS = new Set<AnyBlock["type"]>(["response_start", "response_end"]);

const parsedTexts = new WeakMap<TextDone, ReplyFactoryFences>();

function textFences(block: TextDone): ReplyFactoryFences {
  const cached = parsedTexts.get(block);
  if (cached) return cached;
  const fences: FactoryFence[] = [];
  let trailing: FactoryFence | null = null;
  for (const { language, body, endsText } of scanCodeFences(block.fullText).fences) {
    const fence = parseFactoryFence(language, body);
    if (fence !== null) fences.push(fence);
    if (endsText) trailing = fence;
  }
  const parsed = { fences, trailing };
  parsedTexts.set(block, parsed);
  return parsed;
}

/**
 * The last block that isn't a turn marker, when it's finished text, or `null`. A native
 * harness's live preview isn't finished until its message posts and replaces it.
 */
function endingText(blocks: readonly AnyBlock[]): TextDone | null {
  for (let index = blocks.length - 1; index >= 0; index--) {
    const block = blocks[index]!;
    if (TURN_MARKERS.has(block.type)) continue;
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
 * The Factory blocks in the reply after the chat's last user message, or `null` when there
 * is no reply yet. Each finished text is parsed once.
 */
export function newestReplyFactoryFences(blocks: readonly AnyBlock[]): ReplyFactoryFences | null {
  const start = blocks.findLastIndex((block) => block.type === "user_message") + 1;
  const reply = blocks.slice(start);
  if (reply.length === 0) return null;
  const ending = endingText(reply);
  return {
    fences: reply.flatMap((block) => (block.type === "text_done" ? textFences(block).fences : [])),
    trailing: ending === null ? null : textFences(ending).trailing,
  };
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
