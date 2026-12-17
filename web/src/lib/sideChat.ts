import type { Bubble } from "@/lib/renderItems";

/**
 * `/side` side-chat helpers.
 *
 * A side chat forks the current conversation into its own chat, opened as a
 * soft tab in the Workspace rail — the main transcript is never touched, so a
 * `/side` message must not leave an optimistic bubble behind. Kept beside the
 * wire code so the composer, the store, and the server agree on what counts as
 * the command, and so which harnesses support side chat lives in exactly one
 * place (`supportsSideChat`).
 */

/** Prefix that opens a side chat. The trailing space keeps `/sidebar` out. */
export const SIDE_CHAT_COMMAND_PREFIX = "/side ";

export const SIDE_CHAT_SETTINGS_MUTATION = "side-chat-settings";

/** Shared by the picker and every send/queue gate for the same child. */
export function sideChatSettingsMutationKey(sessionId: string) {
  return [SIDE_CHAT_SETTINGS_MUTATION, sessionId] as const;
}

/** A fresh id for a side-chat rail tab whose fork isn't created yet. */
export function newPendingSideChatId(): string {
  return `pending:${crypto.randomUUID()}`;
}

/**
 * Whether the viewer can start a `/side` panel side chat in this session.
 *
 * The single onboarding point for side chat across the web app: the composer
 * slash command, the `+` trays, the busy-send bypass, and the text-selection
 * "Ask in side chat" action all gate on this. Side chat is now generic — every
 * harness forks the conversation and continues it in a rail tab — so this is
 * on for all of them. Codex uses its native ephemeral fork
 * (:func:`usesNativeSideChatFork`); the rest fork server-side and run in the
 * parent's workspace. To withhold side chat from a future harness, gate it here.
 * Only the owner of the session's root can start side chats (see
 * `useCanStartSideChat`); the server enforces it too.
 */
export function supportsSideChat(
  harness: string | null | undefined,
  canStartSideChat: boolean,
): boolean {
  return typeof harness === "string" && harness.length > 0 && canStartSideChat;
}

/**
 * Whether a harness drives its side chat through the *native* Codex ephemeral
 * fork (typed `/side` reaches the runner as plaintext, which forks in-process
 * and stays prompt-cache-warm) rather than the generic server-side fork.
 *
 * The two paths diverge only in how the child is created; both surface it as a
 * side-chat rail tab. Gated in one place so the composer's send routing and the
 * store's optimistic-bubble suppression can't disagree.
 */
export function usesNativeSideChatFork(harness: string | null | undefined): boolean {
  return harness === "codex-native";
}

/**
 * Whether `text` is a `/side <question>` command.
 *
 * Mirrors `side_chat_question_from_text` in
 * `omnigent/harnesses/codex_native/side_chat.py` — the two must agree, or the
 * text is either stranded in the parent chat or dropped entirely.
 */
export function isSideChatCommand(text: string): boolean {
  if (!text.startsWith(SIDE_CHAT_COMMAND_PREFIX)) return false;
  return text.slice(SIDE_CHAT_COMMAND_PREFIX.length).trim().length > 0;
}

/** Optional model and effort picks for a side chat’s first turn. */
export interface SideChatModelSettings {
  modelOverride?: string;
  reasoningEffort?: string | null;
}

const SIDE_CHAT_SUMMARY_PREFIX = "From a side chat:\n\n";
const SIDE_CHAT_SUMMARY_MAX_CHARS = 1200;

/**
 * Starting text for the "Send to main chat" review: the side chat's latest
 * answer, trimmed to a short excerpt. The user edits it before it is sent, so
 * this only has to be a sensible default. Empty when the side chat has no
 * answer yet.
 */
export function sideChatSummaryDraft(bubbles: readonly Bubble[]): string {
  for (let index = bubbles.length - 1; index >= 0; index -= 1) {
    const bubble = bubbles[index]!;
    if (bubble.kind !== "assistant") continue;
    const text = bubble.items
      .flatMap((item) =>
        item.kind === "text" && item.phase !== "commentary" ? [item.text.trim()] : [],
      )
      .filter((part) => part.length > 0)
      .join("\n\n");
    if (text.length === 0) continue;
    if (text.length <= SIDE_CHAT_SUMMARY_MAX_CHARS) return SIDE_CHAT_SUMMARY_PREFIX + text;
    const cut = text.slice(0, SIDE_CHAT_SUMMARY_MAX_CHARS);
    const wordEnd = cut.lastIndexOf(" ");
    return `${SIDE_CHAT_SUMMARY_PREFIX}${(wordEnd > 0 ? cut.slice(0, wordEnd) : cut).trimEnd()}…`;
  }
  return "";
}
