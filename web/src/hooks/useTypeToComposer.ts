// Typing while focus is in the conversation, or nowhere, starts a message: the
// keystroke moves focus to the chat composer, which then receives the character.
// A side chat claims only keys typed with focus inside it, so it never competes
// with the main chat for keys typed with focus nowhere.
// Chords (Cmd/Ctrl/Alt), Space (which scrolls the transcript), keys that a
// waiting question or a dialog took, a fullscreen view, a focused dropdown's
// type-to-select, and IME composition are left alone.

import { type RefObject, useEffect, useRef } from "react";

import { useIsEmbedded } from "@/lib/embedded";
import { getEmbedRoot } from "@/lib/host";
import { isFocusInDialogOrMenu, isKeyOwningOverlayOpen, isTextEntry } from "@/lib/hotkeys";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { isNativeShell } from "@/lib/nativeBridge";

export interface TypeToComposerOptions {
  /** Pass `false` to disable. Defaults to enabled. */
  enabled?: boolean;
  /** Whether keys typed with focus on no control count, as for the main chat. Defaults to true. */
  whenNothingFocused?: boolean;
}

/** Whether `event` should carry its character into the composer. */
export function typesIntoComposer(
  event: KeyboardEvent,
  conversation: HTMLElement | null,
  { whenNothingFocused = true }: Pick<TypeToComposerOptions, "whenNothingFocused"> = {},
): boolean {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return false;
  if (event.key.length !== 1 || event.key === " ") return false;
  if (isImeCompositionKeyEvent({ nativeEvent: event })) return false;
  const active = document.activeElement;
  // A click on transcript text can focus an embed's root, which counts as no control.
  if (active instanceof HTMLElement && active !== document.body && active !== getEmbedRoot()) {
    if (!conversation?.contains(active) || isTextEntry(active)) return false;
    // A native dropdown picks its option by the typed letter.
    if (active instanceof HTMLSelectElement) return false;
  } else if (!whenNothingFocused) {
    return false;
  }
  // A fullscreen table or diagram covers the composer while focus stays behind it.
  return !isFocusInDialogOrMenu() && !isKeyOwningOverlayOpen();
}

/**
 * Focus the composer when the user starts typing in the conversation.
 *
 * @param focusComposer Focus the composer; a no-op where it can't take text.
 * @param conversation The conversation area that counts as being in the chat.
 */
export function useTypeToComposer(
  focusComposer: () => void,
  conversation: RefObject<HTMLElement | null>,
  { enabled = true, whenNothingFocused = true }: TypeToComposerOptions = {},
): void {
  const latest = useRef(focusComposer);
  latest.current = focusComposer;
  const isEmbedded = useIsEmbedded();

  useEffect(() => {
    if (!enabled) return;
    // Bubble phase on window, so a waiting question's capture-phase keys go first.
    const handler = (event: KeyboardEvent): void => {
      // Embedded, typing in the host page around the app stays there. A native
      // shell has no host page, and its unfocusable root leaves a click on
      // transcript text with focus on the body.
      const embedRoot = getEmbedRoot();
      const inHostPage = !embedRoot || !event.composedPath().includes(embedRoot);
      if (isEmbedded && !isNativeShell() && inHostPage) return;
      if (typesIntoComposer(event, conversation.current, { whenNothingFocused })) latest.current();
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [enabled, whenNothingFocused, conversation, isEmbedded]);
}
