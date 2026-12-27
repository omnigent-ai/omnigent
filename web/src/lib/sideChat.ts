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
 * Whether a session is a Codex native side chat or sub-agent child whose turns
 * run on the parent's app-server thread, which takes text only.
 *
 * Mirrors the server's `_codex_side_chat_thread_id`: a sub-agent child with a
 * parent and a sub-agent thread id label. A main Codex session is not one.
 */
export function isCodexSideChatChild(
  session:
    | { kind?: string | null; parentSessionId?: string | null; labels?: Record<string, string> }
    | null
    | undefined,
): boolean {
  return (
    session?.kind === "sub_agent" &&
    !!session.parentSessionId &&
    session.labels?.["omnigent.wrapper"] === "codex-native-ui-subagent" &&
    !!session.labels["omnigent.codex_native.subagent_thread_id"]
  );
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

/** Whether the side chat has said something worth summarising: a final-answer text reply. */
export function sideChatHasAnswer(bubbles: readonly Bubble[]): boolean {
  return bubbles.some(
    (bubble) =>
      bubble.kind === "assistant" &&
      bubble.items.some(
        (item) => item.kind === "text" && item.phase !== "commentary" && item.text.trim() !== "",
      ),
  );
}

/**
 * The message "Send to main chat" puts in the side chat. The agent does the summarising and
 * delivery, so the main session is named explicitly: a side chat's agent is not told its source.
 */
export function sideChatSendToMainPrompt(mainSessionId: string): string {
  return (
    "Please write a short summary of this side chat and send it to the main chat " +
    `(session ${mainSessionId}) with sys_session_message.`
  );
}
