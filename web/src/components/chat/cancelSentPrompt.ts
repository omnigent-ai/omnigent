// Ctrl+C in the composer cancels the prompt the viewer just sent, as Claude Code's does:
// the turn stops, and a prompt the agent hasn't started answering goes back to the composer.

import { create } from "zustand";

import type {
  ComposerKeyboardEvent,
  ComposerTextTarget,
} from "@/components/composer/engine/composerInput";
import type { AnyBlock } from "@/lib/blocks";
import type { PendingUserMessage } from "@/store/chatStore";
import { getCurrentUserId } from "@/lib/identity";
import { isSystemUserContent } from "@/lib/systemMessage";

import { userMessageBody, userMessageOrigin } from "./chatBubbleParts";

/** Blocks a turn shows before the agent answers: thinking, and the turn's own bookkeeping. */
const BEFORE_ANSWER: ReadonlySet<AnyBlock["type"]> = new Set<AnyBlock["type"]>([
  "response_start",
  "routing_decision",
  "retry",
  "reasoning_start",
  "reasoning_chunk",
  "reasoning_block",
]);

/** Ctrl+C, with literal Control on macOS too, where ⌘C copies. Callers skip it over a selection. */
export function isCancelSentPromptKey(
  e: Pick<ComposerKeyboardEvent, "key" | "code" | "ctrlKey" | "metaKey" | "altKey" | "shiftKey">,
): boolean {
  if (!e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return false;
  const key = e.key.toLowerCase();
  // The physical C key counts only on layouts without Latin letters, not as Dvorak's J.
  return key === "c" || (e.code === "KeyC" && !/^[a-z]$/.test(key));
}

/** Whether the composer input has text selected, which Ctrl+C copies instead. */
export function hasSelectedText(
  target: Pick<ComposerTextTarget, "selectionStart" | "selectionEnd">,
) {
  return target.selectionStart !== target.selectionEnd;
}

// The viewer's latest prompt if the agent has neither written nor run anything for it, else
// null. A prompt still being delivered doesn't count: it may reach the agent after the stop.
export function unansweredPromptText(
  blocks: readonly AnyBlock[],
  pendingUserMessages: readonly PendingUserMessage[],
): string | null {
  if (pendingUserMessages.length > 0) return null;
  for (let index = blocks.length - 1; index >= 0; index -= 1) {
    const block = blocks[index]!;
    if (BEFORE_ANSWER.has(block.type)) continue;
    if (block.type !== "user_message" || block.ctx.itemId === null) return null;
    if (block.origin !== undefined || isSystemUserContent(block.content)) return null;
    // Another session's message would come back without saying who sent it.
    if (userMessageOrigin(block.content) !== null) return null;
    const author = block.ctx.createdBy;
    if (author !== undefined && author !== getCurrentUserId()) return null;
    // Only the text could come back, so a prompt with attachments stays where it is.
    if (block.content.some((part) => part.type === "input_image" || part.type === "input_file"))
      return null;
    const text = userMessageBody(block.content);
    return text.trim() === "" ? null : text;
  }
  return null;
}

/** A prompt Ctrl+C put back in the composer while the stop it sent was on its way. */
export interface CancelledPrompt {
  /** Which Ctrl+C put it back, so a later one in another session isn't overwritten. */
  restoreId: number;
  sessionId: string;
  /** The composer's text once the prompt showed; null until then. */
  text: string | null;
  /** The agent may still be working on it, so an unedited copy would be sent twice. */
  stopFailed: boolean;
}

/** The latest prompt put back, until its stop settles; the composer takes it back on failure. */
export const useCancelledPrompt = create<{ cancelled: CancelledPrompt | null }>(() => ({
  cancelled: null,
}));

let lastRestoreId = 0;

/** Tracks a prompt Ctrl+C put back in *sessionId*; call `stopFailed` if its stop doesn't land. */
export function trackCancelledPrompt(sessionId: string) {
  const restoreId = ++lastRestoreId;
  let text: string | null = null;
  let stopFailed = false;
  const record = () => {
    const current = useCancelledPrompt.getState().cancelled;
    // Settled and cleared stops stay cleared unless this one failed after all.
    const ours = current === null ? stopFailed : current.restoreId === restoreId;
    if (ours)
      useCancelledPrompt.setState({ cancelled: { restoreId, sessionId, text, stopFailed } });
  };
  useCancelledPrompt.setState({ cancelled: { restoreId, sessionId, text, stopFailed } });
  return {
    shown(composerText: string) {
      text = composerText;
      record();
    },
    stopFailed() {
      stopFailed = true;
      record();
    },
  };
}
