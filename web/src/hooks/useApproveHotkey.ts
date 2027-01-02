// Cmd+Enter (Ctrl+Enter on Win/Linux) accepts the pending harness approval
// prompt — the keyboard equivalent of clicking "Accept" on an ApprovalCard —
// and Esc declines it, as in the Claude Code terminal UI. Bind ONCE at the app shell.
//
// Runs in the CAPTURE phase so it can intercept the keystroke before the
// composer's own Enter-to-send handler (which fires during bubble and would
// otherwise submit the draft first). When it actually accepts an approval it
// stops the event so the composer never sees it; when nothing is pending it
// leaves the event untouched, so Cmd/Ctrl+Enter keeps whatever meaning it had.
//
// Only plain accept/decline prompts (command, edit, plan, codex command) are
// accepted. AskUserQuestion elicitations are skipped: they require choosing a
// specific option, so a blanket "accept" carries no answer and the user must
// pick on the card itself. An elicitation whose `requestedSchema` names
// fields is skipped for exactly that reason — the server asked for values,
// and accepting from the keyboard would send it none of them.
//
// A chord that lands in a text field holding a draft is also skipped: the
// user was mid-composition when the prompt appeared, and Cmd/Ctrl+Enter is a
// send chord there (the ONLY send key under the Mod+Enter preference). A
// keystroke that expressed send intent must never resolve a permission
// prompt that mounted moments earlier.

import { useEffect } from "react";
import { isClaudeMcpUrlConsent } from "@/lib/claudeMcpUrl";
import { create } from "zustand";

import { schemaFields } from "@/components/blocks/ElicitationSchemaForm";
import { dictationKeyOwner } from "@/lib/dictationKeys";
import { useIsEmbedded } from "@/lib/embedded";
import { getEmbedRoot } from "@/lib/host";
import {
  isFocusInDialogOrMenu,
  isEscapeOwnerOpen,
  isKeyOwningOverlayOpen,
  isMacPlatform,
  isTextEntry,
} from "@/lib/hotkeys";
import { composerTargetOf } from "@/components/composer/engine/composerInput";
import type { AnyBlock, ElicitationBlock } from "@/lib/blocks";
import { matchesShortcut, shortcutKeys } from "@/lib/shortcuts/registry";
import { useChatStore } from "@/store/chatStore";

/** Glyphs for the chord this hook matches; shown on the Approve button it would press. */
export const APPROVE_KEYS = shortcutKeys("approval.accept");
/** Glyph for the key that declines; shown on the Reject button it would press. */
export const DECLINE_KEYS = shortcutKeys("approval.decline");

/**
 * Marks an element that binds ⌘↵ (Ctrl+↵ off macOS) itself, such as a row that opens
 * in a new tab: with it focused, the chord is its own, never a prompt's accept.
 */
export const OWNS_COMMAND_ENTER_ATTRIBUTE = "data-owns-command-enter";

/** Elements marked as owning ⌘↵, such as the file editor, which inserts a line below with it. */
const COMMAND_ENTER_OWNERS = `[${OWNS_COMMAND_ENTER_ATTRIBUTE}]`;

/**
 * Whether Esc belongs to something else: an open dialog or modal, menu, composer
 * suggestion list, /btw answer, open panel or dictation that closes on Escape, or a
 * text field other than the chat composer.
 */
function escapeBelongsElsewhere(target: EventTarget | null): boolean {
  if (isFocusInDialogOrMenu() || document.querySelector("[data-btw-overlay]") !== null) return true;
  // A fullscreen view or the model/effort preview can be open with focus left outside it.
  if (isKeyOwningOverlayOpen()) return true;
  if (isEscapeOwnerOpen()) return true;
  if (!(target instanceof HTMLElement)) return false;
  const composer = target.closest<HTMLElement>("[data-composer-card]:not([data-side-chat])");
  if (composer) return composer.dataset.suggestionsOpen === "true";
  return isTextEntry(target);
}

/** How many mounted shells bind the chord; the standalone approval page has none. */
const useApproveHotkeyBindings = create<{ count: number }>(() => ({ count: 0 }));

// Pending prompts with a card in the open chat. Esc declines only one of these, so it
// can't decline the chat's prompt from Settings, or from its copy in Inbox.
const promptsOnScreen = new Map<string, number>();

/** Marks a pending prompt's card as shown in the open chat while it is mounted. */
export function useApprovalPromptOnScreen(elicitationId: string, pending: boolean): void {
  useEffect(() => {
    if (!pending) return;
    promptsOnScreen.set(elicitationId, (promptsOnScreen.get(elicitationId) ?? 0) + 1);
    return () => {
      const count = (promptsOnScreen.get(elicitationId) ?? 1) - 1;
      if (count > 0) promptsOnScreen.set(elicitationId, count);
      else promptsOnScreen.delete(elicitationId);
    };
  }, [elicitationId, pending]);
}

/**
 * The prompt ⌘↵ would approve and Esc would decline: the newest pending prompt
 * in the open chat, when it takes a plain verdict and has been delivered. A
 * newer form or an unconfirmed delivery hides every older approval.
 */
export function approveHotkeyTarget(blocks: readonly AnyBlock[]): string | null {
  for (let index = blocks.length - 1; index >= 0; index -= 1) {
    const block = blocks[index];
    if (!isPendingElicitation(block)) continue;
    if (block.nativeDelivery && block.nativeDelivery.state !== "ready") return null;
    const takesAPlainVerdict =
      !block.askUserQuestion &&
      !isClaudeMcpUrlConsent(block.policyName, block.url) &&
      schemaFields(block.requestedSchema).length === 0;
    return takesAPlainVerdict ? block.elicitationId : null;
  }
  return null;
}

function isPendingElicitation(block: AnyBlock | undefined): block is ElicitationBlock {
  return block?.type === "elicitation" && block.status === "pending";
}

/** Whether ⌘↵ and Esc act on this prompt, so its buttons can name them. */
export function useApprovesOnHotkey(elicitationId: string, pending: boolean): boolean {
  const bound = useApproveHotkeyBindings((state) => state.count > 0);
  const target = useChatStore(
    (state) => pending && approveHotkeyTarget(state.blocks) === elicitationId,
  );
  return bound && target;
}

/**
 * Whether the keystroke landed in a text field that holds a draft — the
 * signature of a user mid-composition, for whom Cmd/Ctrl+Enter means "send
 * what I typed", never "approve the prompt that just appeared". A field can
 * hold a sendable draft its text can't show (pending attachments or
 * @-mentions with an empty value), so the composer marks itself with
 * `data-has-draft` and that marker counts too. An EMPTY, unmarked field
 * carries no send intent, so the chord still accepts from there (the common
 * post-send state, where focus may remain in the cleared composer).
 */
export function isDraftingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  // Complete send intent (text OR attachments OR mentions), as declared by
  // the field itself — a bare value check can't see non-text drafts.
  if (target.dataset.hasDraft === "true") return true;
  // A composer input of any engine, textarea included.
  const composer = composerTargetOf(target);
  if (composer) return composer.value.length > 0;
  if (target instanceof HTMLTextAreaElement) return target.value.length > 0;
  if (target instanceof HTMLInputElement) {
    // Only text-like inputs carry a typed draft; a checkbox/radio value is a
    // constant ("on"), not something the user composed.
    const textLike = /^(?:text|search|url|tel|email|password|number)$/;
    return textLike.test(target.type) && target.value.length > 0;
  }
  return target.isContentEditable && (target.textContent ?? "").trim().length > 0;
}

export function useApproveHotkey(isMac = isMacPlatform(), disabled = false): void {
  const isEmbedded = useIsEmbedded();
  useEffect(() => {
    if (disabled) return;

    const handler = (e: globalThis.KeyboardEvent): void => {
      // Embedded, keys from the host page around the app aren't the app's.
      const embedRoot = getEmbedRoot();
      if (isEmbedded && (!embedRoot || !e.composedPath().includes(embedRoot))) return;
      if ((e.key === "Enter" || e.key === "Escape") && (e.repeat || dictationKeyOwner(e))) return;
      if (e.key === "Escape") {
        if (e.isComposing || !matchesShortcut(e, "approval.decline")) return;
        if (escapeBelongsElsewhere(e.target)) return;
        const { blocks, submitApproval } = useChatStore.getState();
        const target = approveHotkeyTarget(blocks);
        if (target === null || !promptsOnScreen.has(target)) return;
        // Ahead of the composer's Esc-to-stop: declining is what Esc means here.
        e.preventDefault();
        e.stopPropagation();
        void submitApproval(target, "decline");
        return;
      }
      // Platform command modifier, not Alt/Shift (mirrors the session-switch guard):
      // only ⌘↵ on macOS and only Ctrl+↵ on Win/Linux.
      if (!matchesShortcut(e, "approval.accept", { mac: isMac })) return;

      // Mid-composition chord — a send intent aimed at the draft, not a
      // verdict. Leave the event for the composer's own handler (whose
      // send path is separately gated while a prompt is pending).
      if (isDraftingTarget(e.target)) return;
      // A marked owner of ⌘↵ keeps it. The chat composer is a CodeMirror editor too, but an
      // empty one still answers the prompt, so being an editor alone isn't enough.
      if (e.target instanceof Element && e.target.closest(COMMAND_ENTER_OWNERS)) return;

      const { blocks, submitApproval } = useChatStore.getState();
      const target = approveHotkeyTarget(blocks);
      if (target === null) return;

      // Intercept before the composer's Enter-to-send handler runs.
      e.preventDefault();
      e.stopPropagation();
      void submitApproval(target, "accept");
    };

    window.addEventListener("keydown", handler, true);
    useApproveHotkeyBindings.setState((state) => ({ count: state.count + 1 }));
    return () => {
      window.removeEventListener("keydown", handler, true);
      useApproveHotkeyBindings.setState((state) => ({ count: state.count - 1 }));
    };
  }, [disabled, isMac, isEmbedded]);
}
